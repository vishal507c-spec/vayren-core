"""Shared research-universe store: revisions, stale writes, recovery, restore."""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

import pytest  # noqa: E402

from strategy.research_universe import (  # noqa: E402
    READ_ONLY_MESSAGE,
    ResearchUniverseError,
    ResearchUniverseStore,
    StaleUniverseError,
    universe_fingerprint,
)


def _commit(store: ResearchUniverseStore, expected: int, selected=("NSE:TCS",)):
    return store.commit(
        member_ids=("NSE:EQUITY:RELIANCE", "NSE:EQUITY:TCS"),
        members=("NSE:RELIANCE", "NSE:TCS"),
        selected_ids=tuple(f"NSE:EQUITY:{s.split(':')[-1]}" for s in selected),
        selected=tuple(selected),
        expected_revision=expected,
        source="test",
    )


def test_missing_store_is_missing_and_not_a_fallback(tmp_path: Path) -> None:
    loaded = ResearchUniverseStore(tmp_path).load()
    assert loaded.snapshot is None
    assert loaded.error == ""
    assert not loaded.read_only


def test_first_commit_requires_revision_zero(tmp_path: Path) -> None:
    store = ResearchUniverseStore(tmp_path)
    snapshot = _commit(store, 0)
    assert snapshot.revision == 1
    assert snapshot.selected == ("NSE:TCS",)
    assert json.loads(store.path.read_text(encoding="utf-8"))["revision"] == 1
    with pytest.raises(StaleUniverseError):
        _commit(store, 0, selected=("NSE:RELIANCE",))


def test_stale_base_is_refused_and_current_is_untouched(tmp_path: Path) -> None:
    store = ResearchUniverseStore(tmp_path)
    _commit(store, 0)
    _commit(store, 1)
    with pytest.raises(StaleUniverseError):
        _commit(store, 0, selected=("NSE:RELIANCE",))
    loaded = store.load()
    assert loaded.snapshot is not None
    assert loaded.snapshot.revision == 2
    assert loaded.snapshot.selected == ("NSE:TCS",)


def test_selection_outside_membership_is_rejected(tmp_path: Path) -> None:
    store = ResearchUniverseStore(tmp_path)
    with pytest.raises(ResearchUniverseError):
        store.commit(
            member_ids=("NSE:EQUITY:RELIANCE",),
            members=("NSE:RELIANCE",),
            selected_ids=("NSE:EQUITY:TCS",),
            selected=("NSE:TCS",),
            expected_revision=0,
            source="test",
        )


def test_duplicate_or_misaligned_entries_are_rejected(tmp_path: Path) -> None:
    store = ResearchUniverseStore(tmp_path)
    with pytest.raises(ResearchUniverseError):
        store.commit(
            member_ids=("NSE:EQUITY:RELIANCE", "NSE:EQUITY:RELIANCE"),
            members=("NSE:RELIANCE", "NSE:RELIANCE"),
            selected_ids=(),
            selected=(),
            expected_revision=0,
            source="test",
        )


def test_restore_creates_a_new_auditable_revision(tmp_path: Path) -> None:
    store = ResearchUniverseStore(tmp_path)
    _commit(store, 0, selected=("NSE:RELIANCE",))
    _commit(store, 1, selected=("NSE:TCS",))
    restored = store.restore(1, expected_revision=2)
    assert restored.revision == 3
    assert restored.restored_from == 1
    assert restored.selected == ("NSE:RELIANCE",)
    # History is append-only: the restored-from revision is still readable.
    assert [snap.revision for snap in store.history()] == [1, 2, 3]


def test_corrupt_pointer_recovers_read_only_and_refuses_writes(tmp_path: Path) -> None:
    store = ResearchUniverseStore(tmp_path)
    _commit(store, 0)
    _commit(store, 1)
    store.path.write_text("{not json", encoding="utf-8")

    loaded = store.load()
    assert loaded.read_only
    assert loaded.stale
    assert loaded.snapshot is not None
    assert loaded.snapshot.revision == 2

    with pytest.raises(ResearchUniverseError) as excinfo:
        _commit(store, loaded.revision)
    assert READ_ONLY_MESSAGE in str(excinfo.value)

    # An explicit restore is the only path back to a writable store.
    restored = store.restore(2, expected_revision=loaded.revision)
    assert restored.revision == 3
    assert not store.load().read_only


def test_tampered_revision_is_detected_by_fingerprint(tmp_path: Path) -> None:
    store = ResearchUniverseStore(tmp_path)
    _commit(store, 0)
    revision = tmp_path / "live" / "research_universe" / "revisions" / "000001.json"
    data = json.loads(revision.read_text(encoding="utf-8"))
    data["selected_ids"] = ["NSE:EQUITY:INFY"]
    revision.write_text(json.dumps(data), encoding="utf-8")

    loaded = store.load()
    assert loaded.snapshot is None
    assert loaded.read_only
    assert loaded.error


def test_fingerprint_is_order_independent() -> None:
    assert universe_fingerprint(("a", "b"), ("b",)) == universe_fingerprint(("b", "a"), ("b",))


def test_commit_heals_a_pointer_that_lags_the_newest_revision(tmp_path: Path) -> None:
    store = ResearchUniverseStore(tmp_path)
    _commit(store, 0)
    _commit(store, 1)
    pointer = json.loads(store.path.read_text(encoding="utf-8"))
    pointer["revision"] = 1
    store.path.write_text(json.dumps(pointer), encoding="utf-8")

    # The newer immutable revision is committed; loading heals the pointer.
    loaded = store.load()
    assert loaded.snapshot is not None
    assert loaded.snapshot.revision == 2
    assert json.loads(store.path.read_text(encoding="utf-8"))["revision"] == 2
