"""Authoritative symbol universe for the Historical Download console.

The download list is the exchange instrument master (NSE cash equities), NOT
the per-symbol candle inventory. Candle DBs only answer "do we already have
bars?" — they must never decide which stocks an operator may download.

The catalog cache is shared with Strategy Lab / Live (``catalog_path``). A
fresh authoritative cache is read as-is; a missing/stale one is refreshed from
the provider at most once per ``refresh_interval_s`` so gateway snapshots stay
cheap. A failed refresh with no prior cache fails closed to an empty universe
with an actionable error — the development seed is never presented as a
complete stock universe.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from strategy.instrument_master import (
    CatalogSnapshot,
    catalog_path,
    fetch_instruments_csv,
    load_catalog,
    refresh_catalog,
)

DEFAULT_REFRESH_INTERVAL_S = 3600.0


class DownloadUniverseService:
    """Read the NSE instrument master without coupling to candle DBs."""

    def __init__(
        self,
        data_dir: Path | str,
        *,
        fetch: Callable[[], str] | None = None,
        refresh_interval_s: float = DEFAULT_REFRESH_INTERVAL_S,
    ) -> None:
        self._catalog_path = catalog_path(data_dir)
        self._fetch: Callable[[], str] = fetch or fetch_instruments_csv
        self._refresh_interval_s = max(0.0, float(refresh_interval_s))
        self._snapshot: CatalogSnapshot | None = None
        self._last_check = 0.0

    def snapshot(self) -> CatalogSnapshot:
        """Current authoritative catalog (never a DB inventory, never the seed)."""
        now = time.monotonic()
        if self._snapshot is None or now - self._last_check >= self._refresh_interval_s:
            cached = load_catalog(self._catalog_path, seed=())
            if cached.is_authoritative and not cached.stale:
                self._snapshot = cached
            else:
                try:
                    self._snapshot = refresh_catalog(self._catalog_path, fetch=self._fetch)
                except Exception as exc:  # noqa: BLE001 - never fail a snapshot on refresh
                    previous = load_catalog(self._catalog_path, seed=())
                    self._snapshot = CatalogSnapshot(
                        symbols=previous.symbols,
                        source=previous.source,
                        fetched_at=previous.fetched_at,
                        error=f"NSE catalog refresh failed: {exc}",
                        stale=True,
                        rejected_rows=previous.rejected_rows,
                        notes=previous.notes,
                    )
            self._last_check = now
        return self._snapshot

    def symbols(self) -> list[str]:
        """All eligible NSE equity symbols, sorted and unique."""
        return list(self.snapshot().symbols)

    def summary(self) -> dict[str, Any]:
        """Honest source/freshness facts for the download snapshot."""
        snap = self.snapshot()
        return {
            "source": snap.source,
            "count": len(snap.symbols),
            "fetched_at": snap.fetched_at,
            "stale": snap.stale,
            "authoritative": snap.is_authoritative,
            "error": snap.error,
        }


__all__ = ["DEFAULT_REFRESH_INTERVAL_S", "DownloadUniverseService"]
