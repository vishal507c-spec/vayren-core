"""Authoritative LIVE universe resolution across configured strategy universes.

Phase 4 / P1 / P8 guarantees:
1. Authoritative EC2 LIVE symbols are derived strictly from the validated union
   of configured LIVE strategies in ``live/strategy_universes.json``.
2. Valid empty selection resolves to zero symbols cleanly (no NSE-master or
   downloader/watchlist fallback).
3. Missing or corrupt universe files return explicit error states (never
   silently defaulting to all NSE symbols).
4. Capacity overflow returns ``OVER_CAPACITY`` explicitly rather than silently
   truncating tail symbols.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

STATE_AUTHORITATIVE = "AUTHORITATIVE"
STATE_VALID_EMPTY = "VALID_EMPTY"
STATE_MISSING_CONFIG = "MISSING_CONFIG"
STATE_CORRUPT_CONFIG = "CORRUPT_CONFIG"
STATE_OVER_CAPACITY = "OVER_CAPACITY"

DEFAULT_MAX_LIVE_UNIVERSE = 500
HARD_MAX_LIVE_UNIVERSE = 2000

NON_AUTHORITATIVE_CLIENT_SOURCES = frozenset(
    {
        "local-pc-collector",
        "local_collector",
        "pc-collector",
        "background-collector",
        "download-selection",
        "manual-download",
        "watchlist",
        "research",
        "scanner",
    }
)

_SYM_RE = re.compile(r"^[A-Z0-9][A-Z0-9._&-]{0,31}$")


def max_live_universe_capacity(explicit: int | None = None) -> int:
    """Return configured safe EC2 LIVE collector capacity limit."""
    if explicit is not None:
        return max(1, min(HARD_MAX_LIVE_UNIVERSE, int(explicit)))
    raw = os.environ.get("VAYREN_MAX_LIVE_UNIVERSE", "").strip()
    if not raw:
        return DEFAULT_MAX_LIVE_UNIVERSE
    try:
        parsed = int(raw)
    except ValueError:
        return DEFAULT_MAX_LIVE_UNIVERSE
    return max(1, min(HARD_MAX_LIVE_UNIVERSE, parsed))


def _canonical_symbol(raw: object) -> str:
    """Normalize NSE tokens (`NSE:EQ:SBIN`, `NSE:SBIN-EQ`, `sbin`) cleanly."""
    sym = str(raw or "").strip().upper()
    if not sym:
        return ""
    if ":" in sym:
        sym = sym.split(":")[-1].strip()
    if sym.endswith("-EQ"):
        sym = sym[:-3].strip()
    if not _SYM_RE.match(sym):
        return ""
    return sym


@dataclass(frozen=True)
class LiveUniverseResolution:
    """Validated resolution result for EC2 & Desktop LIVE universe synchronization."""

    symbols: tuple[str, ...]
    state: str
    strategy_counts: dict[str, int]
    raw_total: int
    max_capacity: int
    error: str
    source_path: str

    @property
    def ok(self) -> bool:
        return self.state in (STATE_AUTHORITATIVE, STATE_VALID_EMPTY)

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbols": list(self.symbols),
            "count": len(self.symbols),
            "state": self.state,
            "ok": self.ok,
            "strategy_counts": dict(self.strategy_counts),
            "raw_total": self.raw_total,
            "max_capacity": self.max_capacity,
            "error": self.error,
            "source_path": self.source_path,
        }


def _collect_entry_tokens(raw_items: list[Any]) -> list[str]:
    out: list[str] = []
    for item in raw_items:
        sym = _canonical_symbol(item)
        if sym:
            out.append(sym)
    return out


def resolve_live_universe(
    data_dir: str | Path,
    *,
    max_capacity: int | None = None,
) -> LiveUniverseResolution:
    """Resolve authoritative LIVE symbol union from ``live/strategy_universes.json``.

    Supports both StrategyUniverseStore v2 (`{"universes": {...}}`) and
    legacy `"strategies"` / flat dict formats, computing the deterministic
    union across ALL configured LIVE strategies.
    """
    root = Path(data_dir)
    uni_path = root / "live" / "strategy_universes.json"
    cap = max_live_universe_capacity(max_capacity)

    if not uni_path.exists():
        return LiveUniverseResolution(
            symbols=(),
            state=STATE_MISSING_CONFIG,
            strategy_counts={},
            raw_total=0,
            max_capacity=cap,
            error=f"LIVE strategy universe config missing: {uni_path}",
            source_path=str(uni_path),
        )

    try:
        raw_text = uni_path.read_text(encoding="utf-8")
        parsed = json.loads(raw_text)
    except (OSError, ValueError, TypeError) as exc:
        return LiveUniverseResolution(
            symbols=(),
            state=STATE_CORRUPT_CONFIG,
            strategy_counts={},
            raw_total=0,
            max_capacity=cap,
            error=f"corrupt LIVE strategy universe config: {exc}",
            source_path=str(uni_path),
        )

    if not isinstance(parsed, dict):
        return LiveUniverseResolution(
            symbols=(),
            state=STATE_CORRUPT_CONFIG,
            strategy_counts={},
            raw_total=0,
            max_capacity=cap,
            error="corrupt LIVE strategy universe config: root JSON must be an object",
            source_path=str(uni_path),
        )

    strategy_counts: dict[str, int] = {}
    unique_syms: list[str] = []
    seen: set[str] = set()

    def _add_strategy_tokens(strat_name: str, tokens: list[str]) -> None:
        strategy_counts[strat_name] = len(tokens)
        for sym in tokens:
            if sym not in seen:
                seen.add(sym)
                unique_syms.append(sym)

    if "universes" in parsed:
        universes_raw = parsed.get("universes")
        if not isinstance(universes_raw, dict):
            return LiveUniverseResolution(
                symbols=(),
                state=STATE_CORRUPT_CONFIG,
                strategy_counts={},
                raw_total=0,
                max_capacity=cap,
                error="corrupt LIVE strategy universe config: 'universes' must be an object",
                source_path=str(uni_path),
            )
        for strat_id, entry in sorted(universes_raw.items()):
            if not isinstance(entry, dict):
                return LiveUniverseResolution(
                    symbols=(),
                    state=STATE_CORRUPT_CONFIG,
                    strategy_counts={},
                    raw_total=0,
                    max_capacity=cap,
                    error=f"corrupt universe entry for strategy '{strat_id}'",
                    source_path=str(uni_path),
                )
            insts = entry.get("instruments")
            syms = entry.get("symbols")
            if insts is not None and not isinstance(insts, list):
                return LiveUniverseResolution(
                    symbols=(),
                    state=STATE_CORRUPT_CONFIG,
                    strategy_counts={},
                    raw_total=0,
                    max_capacity=cap,
                    error=f"corrupt 'instruments' list for strategy '{strat_id}'",
                    source_path=str(uni_path),
                )
            if syms is not None and not isinstance(syms, list):
                return LiveUniverseResolution(
                    symbols=(),
                    state=STATE_CORRUPT_CONFIG,
                    strategy_counts={},
                    raw_total=0,
                    max_capacity=cap,
                    error=f"corrupt 'symbols' list for strategy '{strat_id}'",
                    source_path=str(uni_path),
                )
        # Validate entry shapes cleanly and compute union across instruments/symbols.
        for strat_id, entry in sorted(universes_raw.items()):
            raw_list: list[Any] = []
            if isinstance(entry.get("symbols"), list) and entry["symbols"]:
                raw_list = list(entry["symbols"])
            elif isinstance(entry.get("instruments"), list):
                raw_list = list(entry["instruments"])
            _add_strategy_tokens(str(strat_id), _collect_entry_tokens(raw_list))
    else:
        source_map = parsed.get("strategies") if "strategies" in parsed else parsed
        if not isinstance(source_map, dict):
            return LiveUniverseResolution(
                symbols=(),
                state=STATE_CORRUPT_CONFIG,
                strategy_counts={},
                raw_total=0,
                max_capacity=cap,
                error="corrupt LIVE strategy universe config: 'strategies' must be an object",
                source_path=str(uni_path),
            )
        for strat_name, entry in sorted(source_map.items()):
            if "strategies" not in parsed and strat_name in ("kind", "version", "updated_at"):
                continue
            if isinstance(entry, dict):
                raw_list_val = (
                    entry.get("symbols")
                    if entry.get("symbols") is not None
                    else entry.get("instruments")
                )
                if raw_list_val is None:
                    raw_list_val = []
                if not isinstance(raw_list_val, list):
                    return LiveUniverseResolution(
                        symbols=(),
                        state=STATE_CORRUPT_CONFIG,
                        strategy_counts={},
                        raw_total=0,
                        max_capacity=cap,
                        error=f"corrupt 'symbols' list for strategy '{strat_name}'",
                        source_path=str(uni_path),
                    )
            elif isinstance(entry, list):
                raw_list_val = entry
            else:
                return LiveUniverseResolution(
                    symbols=(),
                    state=STATE_CORRUPT_CONFIG,
                    strategy_counts={},
                    raw_total=0,
                    max_capacity=cap,
                    error=f"corrupt universe entry for strategy '{strat_name}'",
                    source_path=str(uni_path),
                )
            _add_strategy_tokens(str(strat_name), _collect_entry_tokens(raw_list_val))

    ordered = tuple(sorted(unique_syms))
    if len(ordered) > cap:
        return LiveUniverseResolution(
            symbols=(),
            state=STATE_OVER_CAPACITY,
            strategy_counts=strategy_counts,
            raw_total=len(ordered),
            max_capacity=cap,
            error=(
                f"LIVE universe size ({len(ordered)}) exceeds safe collector capacity ({cap}); "
                "refusing silent truncation"
            ),
            source_path=str(uni_path),
        )
    if not ordered:
        return LiveUniverseResolution(
            symbols=(),
            state=STATE_VALID_EMPTY,
            strategy_counts=strategy_counts,
            raw_total=0,
            max_capacity=cap,
            error="",
            source_path=str(uni_path),
        )
    return LiveUniverseResolution(
        symbols=ordered,
        state=STATE_AUTHORITATIVE,
        strategy_counts=strategy_counts,
        raw_total=len(ordered),
        max_capacity=cap,
        error="",
        source_path=str(uni_path),
    )


__all__ = [
    "DEFAULT_MAX_LIVE_UNIVERSE",
    "HARD_MAX_LIVE_UNIVERSE",
    "NON_AUTHORITATIVE_CLIENT_SOURCES",
    "STATE_AUTHORITATIVE",
    "STATE_CORRUPT_CONFIG",
    "STATE_MISSING_CONFIG",
    "STATE_OVER_CAPACITY",
    "STATE_VALID_EMPTY",
    "LiveUniverseResolution",
    "max_live_universe_capacity",
    "resolve_live_universe",
]
