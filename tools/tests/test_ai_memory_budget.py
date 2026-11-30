"""Startup context budget guard: active AI memory stays compact, history is preserved."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
ACTIVE = ROOT / "docs" / "ai_memory.md"
ARCHIVE = ROOT / "docs" / "archive" / "ai_memory_history.md"
MAX_LINES = 150
MAX_BYTES = 20_000


def test_active_memory_stays_compact() -> None:
    """The startup read must cost kilobytes, not hundreds of kilobytes."""
    data = ACTIVE.read_bytes()
    assert len(data.splitlines()) <= MAX_LINES
    assert len(data) <= MAX_BYTES


def test_active_memory_points_to_full_archive() -> None:
    """Every pruned entry must remain reachable from the active file."""
    text = ACTIVE.read_text(encoding="utf-8", errors="replace")
    assert "docs/archive/ai_memory_history.md" in text


def test_rotated_history_is_preserved() -> None:
    """The 2026-11-30 rotation appended the full previous memory verbatim."""
    text = ARCHIVE.read_text(encoding="utf-8", errors="replace")
    assert "rotated from docs/ai_memory.md on 2026-11-30" in text
    assert "release-v1.38.0-20261130" in text
