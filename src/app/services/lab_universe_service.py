"""Strategy Lab shared research universe — backend side of the selector.

Thin orchestration over the authoritative pieces; it owns no data of its own:

- Lab persistence: :class:`strategy.research_universe.ResearchUniverseStore`
  (``live/research_universe``), one shared Universe and selection.
- LIVE compatibility: the old per-strategy store remains untouched for the
  active deployment path; Lab never reads it as a fallback.
- identity: the canonical registry via the store's resolve path.
- catalog: :mod:`strategy.instrument_master` (verified NSE equity master) for
  search, with an explicit source/staleness/error state.

Saving a Lab selection writes one revision, independent of the active strategy.
Saving strategy code remains a separate command. Nothing here starts, stops
or places trades.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from strategy.instrument_master import (
    CatalogSnapshot,
    catalog_path,
    load_catalog,
    refresh_catalog,
)
from strategy.instrument_registry import NSE_EQUITY_SEED, get_instrument_registry
from strategy.research_universe import (
    NOT_INITIALIZED_MESSAGE,
    ResearchUniverseError,
    ResearchUniverseStore,
    StaleUniverseError,
    UniverseLoad,
)
from strategy.universe_store import (
    StrategyUniverseStore,
    universe_strategy_id,
)

logger = logging.getLogger(__name__)

#: Strategy Lab save states reported back to the UI.
SAVE_SAVED = "saved"
SAVE_REFUSED = "refused"


class LabUniverseService:
    """Shared research-universe read/write and catalog state for the Lab."""

    def __init__(self, data_dir: Path | str) -> None:
        self._data_dir = Path(data_dir)
        self._store = StrategyUniverseStore(self._data_dir / "live" / "strategy_universes.json")
        self._shared_store = ResearchUniverseStore(self._data_dir)
        self._catalog_path = catalog_path(self._data_dir)

    # ── catalog ────────────────────────────────────────────────────────

    def catalog(self) -> CatalogSnapshot:
        snap = load_catalog(self._catalog_path, seed=NSE_EQUITY_SEED)
        get_instrument_registry().load_symbols(snap.symbols)
        return snap

    def refresh(self) -> CatalogSnapshot:
        snap = refresh_catalog(self._catalog_path)
        get_instrument_registry().load_symbols(snap.symbols)
        return snap

    def catalog_summary(self) -> dict[str, Any]:
        catalog = self.catalog()
        return {
            "source": catalog.source,
            "count": len(catalog.symbols),
            "fetched_at": catalog.fetched_at,
            "stale": catalog.stale,
            "authoritative": catalog.is_authoritative,
            "error": catalog.error,
            "notes": list(catalog.notes),
        }

    def refresh_summary(self) -> dict[str, Any]:
        refreshed = self.refresh()
        return {"ok": not refreshed.error, **self.catalog_summary(), "error": refreshed.error}

    # ── shared research universe ──────────────────────────────────────

    def shared_universe(self, *, migrate_local_data: bool = True) -> UniverseLoad:
        """Load the one Lab universe; initialize once from local DB symbols.

        This is a one-time, versioned migration of the locally available
        data-backed set, not a selection and not a catalog fallback. The
        selected subset starts empty so opening Lab never schedules a run.
        Unresolvable identities remain explicit diagnostics.
        """
        loaded = self._shared_store.load()
        if loaded.snapshot is not None or loaded.error or not migrate_local_data:
            return loaded
        symbols = self._local_database_symbols()
        if not symbols:
            return loaded
        return self.migrate_local_data(symbols)

    def _local_database_symbols(self) -> tuple[str, ...]:
        """Discover data-backed symbols without hard-coded counts or aliases."""
        try:
            return tuple(
                sorted(
                    {
                        path.stem.strip().upper()
                        for path in self._data_dir.glob("*.db")
                        if path.stem.strip()
                    }
                )
            )
        except OSError as exc:
            logger.warning("Could not enumerate local candle databases: %s", exc)
            return ()

    def migrate_local_data(self, symbols: tuple[str, ...] | list[str]) -> UniverseLoad:
        """Idempotently seed shared membership from the actual local DB set."""
        existing = self._shared_store.load()
        if existing.snapshot is not None or existing.error:
            return existing
        self.catalog()
        member_ids: list[str] = []
        members: list[str] = []
        unresolved: list[tuple[str, str]] = []
        seen: set[str] = set()
        registry = get_instrument_registry()
        for raw in sorted({str(s).strip().upper() for s in symbols if str(s).strip()}):
            result = registry.resolve(f"NSE:{raw}")
            if result.status == "RESOLVED" and result.instrument is not None:
                instrument = result.instrument
                if instrument.instrument_id in seen:
                    continue
                seen.add(instrument.instrument_id)
                member_ids.append(instrument.instrument_id)
                members.append(instrument.display)
            else:
                unresolved.append((f"NSE:{raw}", result.status))
        try:
            self._shared_store.commit(
                member_ids=tuple(member_ids),
                members=tuple(members),
                selected_ids=(),
                selected=(),
                expected_revision=0,
                source="local-candle-databases",
                note="One-time data-backed migration; selection intentionally starts empty.",
                unresolved=tuple(unresolved),
                migration_version=1,
            )
        except StaleUniverseError:
            # Another process completed the same migration first.
            return self._shared_store.load()
        except ResearchUniverseError as exc:
            return UniverseLoad(error=str(exc), stale=True, read_only=True)
        return self._shared_store.load()

    def _has_local_candle_db(self, symbol: str) -> bool:
        """True only when ``{SYMBOL}.db`` exists locally with a SQLite header."""
        clean = str(symbol or "").strip().upper()
        if not clean or any(ch not in "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_" for ch in clean):
            return False
        path = self._data_dir / f"{clean}.db"
        if not path.is_file():
            return False
        try:
            with open(path, "rb") as handle:
                return handle.read(16) == b"SQLite format 3\x00"
        except OSError:
            return False

    def set_shared_selection(
        self, symbols: list[str] | tuple[str, ...], *, expected_revision: int
    ) -> dict[str, Any]:
        """Atomically replace the shared subset using canonical identities."""
        loaded = self.shared_universe()
        current = loaded.snapshot
        if current is None:
            return {"state": "refused", "error": loaded.error or NOT_INITIALIZED_MESSAGE}
        if loaded.read_only:
            return {"state": "refused", "error": loaded.error or "Universe is read-only."}
        self.catalog()
        registry = get_instrument_registry()
        member_by_id = dict(zip(current.member_ids, current.members, strict=True))
        added_members: list[tuple[str, str]] = []
        selected_ids: list[str] = []
        selected: list[str] = []
        seen: set[str] = set()
        for raw in symbols:
            reference = str(raw).strip().upper()
            if not reference:
                continue
            if ":" not in reference:
                reference = f"NSE:{reference}"
            result = registry.resolve(reference)
            if result.status != "RESOLVED" or result.instrument is None:
                return {"state": "refused", "error": f"{reference}: {result.status}"}
            instrument = result.instrument
            instrument_id = instrument.instrument_id
            if instrument_id not in member_by_id:
                # Newly downloaded candle DBs added after initial migration are
                # valid data-backed members; catalog symbols with NO local DB
                # remain strictly refused.
                if instrument.exchange == "NSE" and self._has_local_candle_db(instrument.symbol):
                    member_by_id[instrument_id] = instrument.display
                    added_members.append((instrument_id, instrument.display))
                else:
                    return {
                        "state": "refused",
                        "error": f"{reference} is outside the shared Universe.",
                    }
            if instrument_id not in seen:
                seen.add(instrument_id)
                selected_ids.append(instrument_id)
                selected.append(member_by_id[instrument_id])
        member_ids = list(current.member_ids)
        members = list(current.members)
        unresolved = current.unresolved
        if added_members:
            added_displays = {disp for _, disp in added_members}
            for inst_id, disp in sorted(added_members, key=lambda pair: pair[1]):
                member_ids.append(inst_id)
                members.append(disp)
            unresolved = tuple(pair for pair in current.unresolved if pair[0] not in added_displays)
        try:
            saved = self._shared_store.commit(
                member_ids=tuple(member_ids),
                members=tuple(members),
                selected_ids=tuple(selected_ids),
                selected=tuple(selected),
                expected_revision=expected_revision,
                source="strategy-lab-selection",
                unresolved=unresolved,
                note="Shared selection updated from Strategy Lab.",
            )
        except ResearchUniverseError as exc:
            return {"state": "refused", "error": str(exc), "revision": current.revision}
        except OSError as exc:
            logger.error("Shared universe persistence failed: %s", exc)
            return {"state": "refused", "error": f"could not write shared Universe: {exc}"}
        return {
            "state": "saved",
            "count": len(saved.selected),
            "revision": saved.revision,
            "fingerprint": saved.fingerprint,
            "selection_fingerprint": saved.selection_fingerprint,
            "symbols": list(saved.selected),
        }

    def create_run_manifest(
        self,
        *,
        symbols: list[str],
        strategy: str,
        parameters: dict[str, Any],
        start: str,
        end: str,
        timeframe: str,
        mode: str,
        data_dir: str,
        exclusions: list[dict[str, str]] | None = None,
    ) -> dict[str, Any]:
        """Persist an immutable, exact-input manifest before a run starts."""
        import datetime
        import uuid

        loaded = self.shared_universe()
        snapshot = loaded.snapshot
        if snapshot is None or loaded.read_only:
            raise ResearchUniverseError(loaded.error or NOT_INITIALIZED_MESSAGE)
        registry = get_instrument_registry()
        expected = set(snapshot.selected_ids)
        selected_ids: list[str] = []
        canonical_symbols: list[str] = []
        for raw in symbols:
            ref = str(raw).strip().upper()
            if ":" not in ref:
                ref = f"NSE:{ref}"
            result = registry.resolve(ref)
            if result.status != "RESOLVED" or result.instrument is None:
                raise ResearchUniverseError(
                    f"Cannot run unresolved instrument {ref}: {result.status}"
                )
            inst = result.instrument
            if inst.instrument_id not in expected:
                raise ResearchUniverseError(
                    f"{inst.display} is not in the applied shared selection."
                )
            if inst.instrument_id not in selected_ids:
                selected_ids.append(inst.instrument_id)
                canonical_symbols.append(inst.display)
        if not selected_ids or set(selected_ids) != expected:
            raise ResearchUniverseError(
                "Run symbols must exactly match the applied shared selection."
            )
        manifest = {
            "kind": "vayren.research_run_manifest",
            "version": 1,
            "run_id": uuid.uuid4().hex,
            "created_at": datetime.datetime.now(datetime.UTC).isoformat(),
            "universe_revision": snapshot.revision,
            "universe_fingerprint": snapshot.fingerprint,
            "selection_fingerprint": snapshot.selection_fingerprint,
            "instrument_ids": selected_ids,
            "symbols": canonical_symbols,
            "strategy": strategy,
            "parameters": dict(parameters),
            "mode": mode,
            "date_range": {"start": start, "end": end},
            "timeframe": timeframe,
            "data_provenance": {"kind": "local-candle-sqlite", "data_dir": str(data_dir)},
            "calendar": "engine default (unchanged)",
            "adjustments": "market-data service default (unchanged)",
            "exclusions": list(exclusions or []),
        }
        manifest_dir = self._shared_store.root / "runs"
        manifest_dir.mkdir(parents=True, exist_ok=True)
        manifest_path = manifest_dir / f"{manifest['run_id']}.json"
        from strategy.research_universe import _atomic_write_json

        _atomic_write_json(manifest_path, manifest)
        manifest["manifest_path"] = str(manifest_path)
        return manifest

    def shared_snapshot(self) -> dict[str, Any]:
        """Stable snapshot contract for every strategy selection in Lab."""
        loaded = self.shared_universe()
        catalog = self.catalog()
        snapshot = loaded.snapshot
        if snapshot is None:
            return {
                "state": "error" if loaded.error else "missing",
                "symbols": [],
                "selected": [],
                "revision": 0,
                "fingerprint": "",
                "selection_fingerprint": "",
                "read_only": loaded.read_only,
                "stale": loaded.stale,
                "error": loaded.error or NOT_INITIALIZED_MESSAGE,
                "catalog": self._catalog_summary(catalog),
            }
        return {
            "state": "error" if loaded.error else "ok",
            "symbols": list(snapshot.members),
            "selected": list(snapshot.selected),
            "member_ids": list(snapshot.member_ids),
            "selected_ids": list(snapshot.selected_ids),
            "revision": snapshot.revision,
            "fingerprint": snapshot.fingerprint,
            "selection_fingerprint": snapshot.selection_fingerprint,
            "unresolved": [list(pair) for pair in snapshot.unresolved],
            "source": snapshot.source,
            "read_only": loaded.read_only,
            "stale": loaded.stale,
            "error": loaded.error,
            "catalog": self._catalog_summary(catalog),
        }

    @staticmethod
    def _catalog_summary(catalog: CatalogSnapshot) -> dict[str, Any]:
        return {
            "source": catalog.source,
            "count": len(catalog.symbols),
            "fetched_at": catalog.fetched_at,
            "stale": catalog.stale,
            "authoritative": catalog.is_authoritative,
            "error": catalog.error,
            "notes": list(catalog.notes),
        }

    def saved_symbols(self, strategy_name: str) -> tuple[str, ...]:
        """Saved NSE display symbols for exactly this strategy (never others)."""
        return self._store.symbols_for(strategy_name)

    def saved_universe(self, strategy_name: str):
        """The stored universe record for this strategy, or None when never saved."""
        return self._store.get(universe_strategy_id(strategy_name))

    def save(self, _strategy_name: str, symbols: list[str]) -> dict[str, Any]:
        """Compatibility wrapper; Lab symbols now update the shared selection."""
        current = self.shared_universe()
        return self.set_shared_selection(
            symbols,
            expected_revision=current.revision,
        )

    def view(self, _strategy_name: str) -> dict[str, Any]:
        """Snapshot block for the shared Lab Universe (strategy is display-only)."""
        return self.shared_snapshot()

    def _result(
        self,
        strategy_name: str,
        state: str,
        *,
        symbols: tuple[str, ...] = (),
        error: str = "",
    ) -> dict[str, Any]:
        catalog = self.catalog()
        return {
            "strategy_id": universe_strategy_id(strategy_name),
            "state": state,
            "symbols": list(symbols),
            "count": len(symbols),
            "error": error,
            "catalog": {
                "source": catalog.source,
                "count": len(catalog.symbols),
                "fetched_at": catalog.fetched_at,
                "stale": catalog.stale,
                "authoritative": catalog.is_authoritative,
                "error": catalog.error,
                "notes": list(catalog.notes),
            },
        }

    def search(self, query: str, limit: int = 50) -> list[str]:
        """Case-insensitive prefix-then-substring search over the catalog."""
        catalog = self.catalog()
        needle = str(query or "").strip().upper()
        if not needle:
            return list(catalog.symbols[:limit])
        prefix = [s for s in catalog.symbols if s.startswith(needle)]
        contains = [s for s in catalog.symbols if needle in s and not s.startswith(needle)]
        return (prefix + contains)[:limit]


__all__ = ["LabUniverseService", "SAVE_REFUSED", "SAVE_SAVED"]
