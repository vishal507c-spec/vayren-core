"""Shared research universe — ONE universe and ONE selection for every strategy.

The Strategy Lab used to persist a separate symbol set per strategy
(``live/strategy_universes.json``). That made a strategy switch silently
replace the visible/selected stocks. This module owns the replacement:

    catalog (instrument master)          identity only, never a selection
    research universe (this module)      common available membership
    shared selection                     the subset research runs execute

Design rules:

- A single authoritative file per data directory
  (``live/research_universe/current.json``) points at one immutable revision
  under ``live/research_universe/revisions/NNNNNN.json``.
- Every commit requires the revision it was based on. A stale base is
  refused, never silently overwritten.
- Revisions are immutable and auditable. Restoring a historical revision
  creates a NEW revision carrying ``restored_from``.
- Loading never falls back to a strategy-local list or the full catalog. A
  corrupt/missing current pointer recovers the newest valid revision for
  display, marks it stale/read-only, and refuses writes until an explicit
  restore.
- Selection order and membership order are preserved; duplicates are
  rejected. Fingerprints sort the identities so they are order-independent.

No broker, no live deployment and no order path touches this store.
"""

from __future__ import annotations

import contextlib
import datetime
import hashlib
import json
import logging
import os
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

UNIVERSE_KIND = "vayren.research_universe"
UNIVERSE_VERSION = 1
CURRENT_KIND = "vayren.research_universe.current"

_CURRENT_NAME = "current.json"
_REVISIONS_DIR = "revisions"
_LOCK_NAME = ".universe.lock"

#: Refusal text the UI may show verbatim.
STALE_BASE_MESSAGE = "Universe changed since this editor was opened. Reopen it and try again."
READ_ONLY_MESSAGE = "Universe is read-only after a load failure. Restore a revision first."
NOT_INITIALIZED_MESSAGE = "No shared research universe is configured yet."


class ResearchUniverseError(RuntimeError):
    """A shared-universe operation was refused."""


class StaleUniverseError(ResearchUniverseError):
    """The caller based a write on a revision that is no longer current."""


class UniverseLoadError(ResearchUniverseError):
    """The persisted universe cannot be trusted for writes."""


def _utcnow_iso() -> str:
    return datetime.datetime.now(datetime.UTC).isoformat()


def _sha256(payload: object) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def universe_fingerprint(member_ids: tuple[str, ...], selected_ids: tuple[str, ...]) -> str:
    """Order-independent fingerprint of membership + shared selection."""
    return _sha256(
        {
            "members": sorted(set(member_ids)),
            "selected": sorted(set(selected_ids)),
        }
    )


def selection_fingerprint(selected_ids: tuple[str, ...]) -> str:
    """Order-independent fingerprint of the shared selection only."""
    return _sha256({"selected": sorted(set(selected_ids))})


@dataclass(frozen=True)
class UniverseSnapshot:
    """One immutable revision of the shared research universe."""

    revision: int
    fingerprint: str
    selection_fingerprint: str
    members: tuple[str, ...]
    member_ids: tuple[str, ...]
    selected: tuple[str, ...]
    selected_ids: tuple[str, ...]
    unresolved: tuple[tuple[str, str], ...] = ()
    source: str = ""
    note: str = ""
    created_at: str = ""
    updated_at: str = ""
    restored_from: int | None = None
    migration_version: int = 0
    read_only: bool = False
    stale: bool = False
    error: str = ""

    @property
    def symbols(self) -> tuple[str, ...]:
        """Compatibility alias: the shared selected display symbols."""
        return self.selected

    @property
    def instrument_ids(self) -> tuple[str, ...]:
        """Compatibility alias: the shared selected canonical ids."""
        return self.selected_ids

    @property
    def member_count(self) -> int:
        return len(self.members)

    @property
    def selected_count(self) -> int:
        return len(self.selected)

    def to_dict(self) -> dict[str, Any]:
        """Wire shape consumed by the Lab snapshot / review bundle."""
        return {
            "kind": UNIVERSE_KIND,
            "version": UNIVERSE_VERSION,
            "revision": self.revision,
            "fingerprint": self.fingerprint,
            "selection_fingerprint": self.selection_fingerprint,
            "members": list(self.members),
            "member_ids": list(self.member_ids),
            "selected": list(self.selected),
            "selected_ids": list(self.selected_ids),
            "symbols": list(self.selected),
            "instrument_ids": list(self.selected_ids),
            "unresolved": [list(pair) for pair in self.unresolved],
            "source": self.source,
            "note": self.note,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "restored_from": self.restored_from,
            "migration_version": self.migration_version,
            "read_only": self.read_only,
            "stale": self.stale,
            "error": self.error,
        }


@dataclass(frozen=True)
class UniverseLoad:
    """Load outcome: a snapshot plus honest failure/recovery flags."""

    snapshot: UniverseSnapshot | None = None
    error: str = ""
    stale: bool = False
    read_only: bool = False
    recovered_from: int | None = None

    @property
    def ok(self) -> bool:
        return self.snapshot is not None and not self.error

    @property
    def revision(self) -> int:
        return self.snapshot.revision if self.snapshot is not None else 0

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "state": "ok" if self.ok else ("error" if self.error else "missing"),
            "error": self.error,
            "stale": self.stale,
            "read_only": self.read_only,
            "recovered_from": self.recovered_from,
        }
        if self.snapshot is not None:
            payload["universe"] = self.snapshot.to_dict()
        return payload


def _normalize_pair(
    ids: tuple[str, ...], displays: tuple[str, ...], label: str
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    if len(ids) != len(displays):
        raise ResearchUniverseError(f"{label} ids and displays must align one-to-one")
    if any(not str(i).strip() for i in ids) or any(not str(s).strip() for s in displays):
        raise ResearchUniverseError(f"{label} cannot contain blank entries")
    if len(set(ids)) != len(ids):
        raise ResearchUniverseError(f"{label} contains duplicate instrument ids")
    if len(set(displays)) != len(displays):
        raise ResearchUniverseError(f"{label} contains duplicate display symbols")
    return tuple(ids), tuple(displays)


def _validate_snapshot_payload(data: dict[str, Any]) -> UniverseSnapshot:
    required = (
        "revision",
        "fingerprint",
        "selection_fingerprint",
        "members",
        "member_ids",
        "selected",
        "selected_ids",
    )
    missing = [key for key in required if key not in data]
    if missing:
        raise UniverseLoadError(f"universe revision missing fields: {', '.join(missing)}")
    try:
        revision = int(data["revision"])
    except (TypeError, ValueError) as exc:
        raise UniverseLoadError("universe revision is not an integer") from exc
    if revision < 1:
        raise UniverseLoadError("universe revision must be positive")
    members = tuple(str(s) for s in data["members"])
    member_ids = tuple(str(s) for s in data["member_ids"])
    selected = tuple(str(s) for s in data["selected"])
    selected_ids = tuple(str(s) for s in data["selected_ids"])
    _normalize_pair(member_ids, members, "members")
    _normalize_pair(selected_ids, selected, "selected")
    if not set(selected_ids).issubset(set(member_ids)):
        raise UniverseLoadError("shared selection contains an instrument outside membership")
    unresolved: tuple[tuple[str, str], ...] = tuple(
        (str(pair[0]), str(pair[1]))
        for pair in (data.get("unresolved") or ())
        if isinstance(pair, (list, tuple)) and len(pair) == 2
    )
    expected_fingerprint = universe_fingerprint(member_ids, selected_ids)
    if data["fingerprint"] != expected_fingerprint:
        raise UniverseLoadError("universe fingerprint does not match its contents")
    expected_selection = selection_fingerprint(selected_ids)
    if data["selection_fingerprint"] != expected_selection:
        raise UniverseLoadError("selection fingerprint does not match its contents")
    snapshot = UniverseSnapshot(
        revision=revision,
        fingerprint=expected_fingerprint,
        selection_fingerprint=expected_selection,
        members=members,
        member_ids=member_ids,
        selected=selected,
        selected_ids=selected_ids,
        unresolved=unresolved,
        source=str(data.get("source") or ""),
        note=str(data.get("note") or ""),
        created_at=str(data.get("created_at") or ""),
        updated_at=str(data.get("updated_at") or ""),
        restored_from=(
            int(data["restored_from"]) if data.get("restored_from") is not None else None
        ),
        migration_version=int(data.get("migration_version") or 0),
    )
    return snapshot


def _snapshot_payload(snapshot: UniverseSnapshot) -> dict[str, Any]:
    payload = snapshot.to_dict()
    payload["kind"] = UNIVERSE_KIND
    payload["version"] = UNIVERSE_VERSION
    return payload


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".universe-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=1)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
        with contextlib.suppress(OSError):
            dir_fd = os.open(str(path.parent), os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


class _FileLock:
    """Small cross-process lock (Windows msvcrt / POSIX flock)."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._fd: int | None = None

    def __enter__(self) -> _FileLock:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._fd = os.open(str(self._path), os.O_CREAT | os.O_RDWR)
        if os.name == "nt":
            if os.fstat(self._fd).st_size == 0:
                os.write(self._fd, b"\0")
                os.fsync(self._fd)
            import msvcrt

            deadline = time.monotonic() + 10.0
            while True:
                try:
                    os.lseek(self._fd, 0, os.SEEK_SET)
                    msvcrt.locking(self._fd, msvcrt.LK_LOCK, 1)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(0.01)
        else:
            import fcntl

            fcntl.flock(self._fd, fcntl.LOCK_EX)
        return self

    def __exit__(self, *_exc: object) -> None:
        if self._fd is None:
            return
        with contextlib.suppress(OSError):
            if os.name == "nt":
                import msvcrt

                os.lseek(self._fd, 0, os.SEEK_SET)
                msvcrt.locking(self._fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._fd, fcntl.LOCK_UN)
        os.close(self._fd)
        self._fd = None


class ResearchUniverseStore:
    """Single-file authority for the shared research universe."""

    def __init__(self, data_dir: Path | str) -> None:
        self._data_dir = Path(data_dir)
        self._root = self._data_dir / "live" / "research_universe"
        self._current = self._root / _CURRENT_NAME
        self._revisions = self._root / _REVISIONS_DIR
        self._lock_path = self._root / _LOCK_NAME
        self._thread_lock = threading.RLock()

    @property
    def path(self) -> Path:
        return self._current

    @property
    def root(self) -> Path:
        return self._root

    # ── load ───────────────────────────────────────────────────────────

    def load(self) -> UniverseLoad:
        """Read the authoritative revision, recovering the last valid one.

        A missing store is an honest ``missing`` (not a fallback). A corrupt
        pointer/current revision falls back to the newest valid revision but
        marks the result stale + read-only so writes cannot destroy evidence.
        """
        with self._thread_lock, _FileLock(self._lock_path):
            return self._load_unlocked()

    def _load_unlocked(self) -> UniverseLoad:
        if not self._root.exists():
            return UniverseLoad()
        current_revision: int | None = None
        current_error = ""
        if self._current.is_file():
            try:
                pointer = json.loads(self._current.read_text(encoding="utf-8"))
                if pointer.get("kind") != CURRENT_KIND:
                    raise UniverseLoadError("current pointer has unknown kind")
                current_revision = int(pointer.get("revision"))
            except (OSError, ValueError, TypeError, UniverseLoadError) as exc:
                current_error = f"universe current pointer unreadable: {exc}"
        revisions = self._revision_files()
        if not revisions:
            if current_error:
                return UniverseLoad(error=current_error, stale=True, read_only=True)
            if self._current.exists():
                return UniverseLoad(
                    error="universe current revision is missing",
                    stale=True,
                    read_only=True,
                )
            return UniverseLoad()
        latest = max(revisions)
        if current_revision is not None:
            candidate = self._read_revision(current_revision)
            if candidate is not None:
                if latest > current_revision:
                    # A crash after writing the immutable revision but before
                    # moving the pointer. The newer revision is committed; heal
                    # the pointer without losing it.
                    with contextlib.suppress(OSError):
                        self._write_pointer(latest)
                    newer = self._read_revision(latest)
                    if newer is not None:
                        return UniverseLoad(snapshot=newer)
                return UniverseLoad(snapshot=candidate)
            current_error = (
                f"universe current revision {current_revision} is unreadable; "
                "recovered the newest valid revision"
            )
        recovered = self._read_revision(latest)
        if recovered is None:
            return UniverseLoad(
                error=current_error or "no valid universe revision found",
                stale=True,
                read_only=True,
            )
        return UniverseLoad(
            snapshot=recovered,
            error=current_error or "universe current pointer was missing; recovered last revision",
            stale=True,
            read_only=True,
            recovered_from=latest,
        )

    def _revision_files(self) -> list[int]:
        if not self._revisions.is_dir():
            return []
        found: list[int] = []
        for path in self._revisions.glob("*.json"):
            try:
                found.append(int(path.stem))
            except ValueError:
                continue
        return sorted(found)

    def _revision_path(self, revision: int) -> Path:
        return self._revisions / f"{revision:06d}.json"

    def _read_revision(self, revision: int) -> UniverseSnapshot | None:
        path = self._revision_path(revision)
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if data.get("kind") != UNIVERSE_KIND:
                raise UniverseLoadError("revision has unknown kind")
            if int(data.get("version")) != UNIVERSE_VERSION:
                raise UniverseLoadError("revision has unknown version")
            return _validate_snapshot_payload(data)
        except (OSError, ValueError, TypeError, UniverseLoadError) as exc:
            logger.warning("research universe revision %s is unreadable: %s", revision, exc)
            return None

    def _write_pointer(self, revision: int) -> None:
        _atomic_write_json(
            self._current,
            {
                "kind": CURRENT_KIND,
                "version": UNIVERSE_VERSION,
                "revision": revision,
                "updated_at": _utcnow_iso(),
            },
        )

    # ── write ──────────────────────────────────────────────────────────

    def commit(
        self,
        *,
        member_ids: tuple[str, ...],
        members: tuple[str, ...],
        selected_ids: tuple[str, ...],
        selected: tuple[str, ...],
        expected_revision: int,
        source: str,
        note: str = "",
        unresolved: tuple[tuple[str, str], ...] = (),
        restored_from: int | None = None,
        migration_version: int | None = None,
        allow_read_only: bool = False,
    ) -> UniverseSnapshot:
        """Append one immutable revision, refusing a stale base or read-only store."""
        normalized_ids, normalized_members = _normalize_pair(member_ids, members, "members")
        selected_normalized_ids, selected_normalized = _normalize_pair(
            selected_ids, selected, "selected"
        )
        if not set(selected_normalized_ids).issubset(set(normalized_ids)):
            raise ResearchUniverseError("shared selection must be a subset of membership")
        if len(set(unresolved)) != len(unresolved):
            raise ResearchUniverseError("unresolved diagnostics contain duplicates")
        with self._thread_lock, _FileLock(self._lock_path):
            load = self._load_unlocked()
            current_revision = 0 if load.snapshot is None else load.snapshot.revision
            if load.read_only and not allow_read_only:
                raise ResearchUniverseError(READ_ONLY_MESSAGE)
            if expected_revision != current_revision:
                raise StaleUniverseError(
                    f"{STALE_BASE_MESSAGE} expected revision {expected_revision}, "
                    f"current revision {current_revision}"
                )
            next_revision = max(self._revision_files(), default=current_revision) + 1
            now = _utcnow_iso()
            created_at = load.snapshot.created_at if load.snapshot is not None else now
            snapshot = UniverseSnapshot(
                revision=next_revision,
                fingerprint=universe_fingerprint(normalized_ids, selected_normalized_ids),
                selection_fingerprint=selection_fingerprint(selected_normalized_ids),
                members=normalized_members,
                member_ids=normalized_ids,
                selected=selected_normalized,
                selected_ids=selected_normalized_ids,
                unresolved=tuple(unresolved),
                source=str(source or ""),
                note=str(note or ""),
                created_at=created_at or now,
                updated_at=now,
                restored_from=restored_from,
                migration_version=(
                    migration_version
                    if migration_version is not None
                    else (load.snapshot.migration_version if load.snapshot is not None else 0)
                ),
            )
            revision_path = self._revision_path(next_revision)
            if revision_path.exists():
                raise ResearchUniverseError(
                    f"refusing to overwrite existing universe revision {next_revision}"
                )
            _atomic_write_json(revision_path, _snapshot_payload(snapshot))
            self._write_pointer(next_revision)
            return snapshot

    def restore(
        self,
        revision: int,
        *,
        expected_revision: int,
        source: str = "restore",
        note: str = "",
    ) -> UniverseSnapshot:
        """Restore historical state as a NEW auditable revision."""
        target = self._read_revision(int(revision))
        if target is None:
            raise ResearchUniverseError(f"universe revision {revision} is not available")
        return self.commit(
            member_ids=target.member_ids,
            members=target.members,
            selected_ids=target.selected_ids,
            selected=target.selected,
            expected_revision=expected_revision,
            source=source,
            note=note or f"restored revision {revision}",
            unresolved=target.unresolved,
            restored_from=target.revision,
            migration_version=target.migration_version,
            allow_read_only=True,
        )

    # ── history ────────────────────────────────────────────────────────

    def history(self) -> tuple[UniverseSnapshot, ...]:
        """All readable revisions, oldest first."""
        with self._thread_lock:
            snapshots = [
                snap for rev in self._revision_files() if (snap := self._read_revision(rev))
            ]
        return tuple(sorted(snapshots, key=lambda snap: snap.revision))


__all__ = [
    "CURRENT_KIND",
    "NOT_INITIALIZED_MESSAGE",
    "READ_ONLY_MESSAGE",
    "STALE_BASE_MESSAGE",
    "ResearchUniverseError",
    "ResearchUniverseStore",
    "StaleUniverseError",
    "UNIVERSE_KIND",
    "UNIVERSE_VERSION",
    "UniverseLoad",
    "UniverseLoadError",
    "UniverseSnapshot",
    "selection_fingerprint",
    "universe_fingerprint",
]
