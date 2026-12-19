"""Tick-master composition (app layer): FYERS source -> validated registry.

Owns the policy glue between the broker-layer FYERS symbol master and the
execution-layer ``TickSizeRegistry`` snapshot:

- one authoritative source (FYERS NSE-CM master), no per-stock calls;
- cross-check against the legacy NSE catalog: a DISAGREEMENT excludes the
  symbol (conflict, never resolved by picking one value blindly);
- stale or unverifiable master marks the snapshot INVALID (new entries fail
  closed) while protective orders keep working with their original prices;
- no network call on the trading path: ``refresh_tick_master`` runs in the
  pre-market startup phase, ``apply_to_registry`` only reads the local cache.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from broker.providers.fyers.symbol_master import (
    cache_is_stale,
    load_tick_master,
    refresh_symbol_master,
)
from strategy.instrument_master import TickSizeRegistry, catalog_path, load_tick_sizes

TICK_MASTER_FILE = "fyers_tick_master.json"


def tick_master_path(data_dir: str | Path) -> Path:
    """Canonical cache location (same live dir as the universe catalog)."""
    return Path(data_dir) / "live" / TICK_MASTER_FILE


def refresh_tick_master(
    data_dir: str | Path, *, fetch: Any = None, force: bool = False
) -> dict[str, Any]:
    """Pre-market bulk refresh (one request, conditional). Never raises."""
    kwargs: dict[str, Any] = {"force": force}
    if fetch is not None:
        kwargs["fetch"] = fetch
    return refresh_symbol_master(tick_master_path(data_dir), **kwargs)


def apply_to_registry(registry: TickSizeRegistry, data_dir: str | Path) -> dict[str, Any]:
    """Load the verified cache into the registry snapshot (local reads only).

    Returns the applied metadata (source, date, conflicts, invalid flag).
    """
    data = load_tick_master(tick_master_path(data_dir))
    legacy_ticks, _legacy_at = load_tick_sizes(catalog_path(data_dir))
    if data is None:
        if legacy_ticks:
            registry.apply_snapshot(
                legacy_ticks,
                meta={"source": "legacy-catalog", "instrument_date": ""},
            )
            return {"source": "legacy-catalog", "invalid": False, "conflicts": 0}
        registry.apply_snapshot({}, meta={"source": "none"}, invalid=True)
        return {
            "source": "none",
            "invalid": True,
            "reason": "no tick master available",
            "conflicts": 0,
        }
    instruments = data.get("instruments") or {}
    ticks: dict[str, float] = {}
    conflicts: list[str] = []
    for sym, row in instruments.items():
        raw_tick = (row or {}).get("tick_size") if isinstance(row, dict) else None
        try:
            tick = float(raw_tick)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            continue
        if tick <= 0:
            continue
        legacy = legacy_ticks.get(str(sym))
        if legacy is not None and abs(float(legacy) - tick) > 1e-9:
            conflicts.append(str(sym))
            continue
        ticks[str(sym)] = tick
    stale = cache_is_stale(data)
    meta = {
        "source": str(data.get("source") or ""),
        "instrument_date": str(data.get("instrument_date") or ""),
        "fetched_at": str(data.get("fetched_at") or ""),
        "checksum": str(data.get("checksum") or "")[:16],
        "conflicts": len(conflicts),
    }
    invalid = stale or bool(conflicts and not ticks)
    registry.apply_snapshot(ticks, meta=meta, invalid=invalid)
    return {
        "source": meta["source"],
        "instrument_date": meta["instrument_date"],
        "invalid": invalid,
        "stale": stale,
        "conflicts": len(conflicts),
        "symbols": len(ticks),
    }


__all__ = [
    "TICK_MASTER_FILE",
    "apply_to_registry",
    "refresh_tick_master",
    "tick_master_path",
]
