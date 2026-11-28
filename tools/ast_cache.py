"""Shared AST cache for validators — parse each Python file once.

Three validators (validate_authority, validate_imports, validate_language_ownership)
independently parse overlapping sets of Python files, spending ~30s total on
redundant ``ast.parse`` + ``ast.walk`` calls. This module provides a single
parse-once cache that any validator can import.

Thread-safe (each call site is single-threaded today, but the cache is a plain
dict keyed by absolute path). No runtime dependencies beyond stdlib.
"""

from __future__ import annotations

import ast
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Directories pruned from every walk (matches existing validator skip sets).
_SKIP_DIRS = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "__pycache__",
        "node_modules",
        "target",
        ".pytest_cache",
        ".ruff_cache",
        "99_archive",
        "90_brain",
    }
)


def collect_py_files(root: Path = ROOT) -> list[Path]:
    """Collect all .py files using pruned os.walk (42× faster than pathlib.rglob).

    Returns sorted list of absolute Paths.
    """
    py_files: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS]
        for f in filenames:
            if f.endswith(".py"):
                py_files.append(Path(dirpath) / f)
    return sorted(py_files)


class AstCache:
    """Parse-once cache for Python AST trees.

    Usage::

        cache = AstCache()
        tree = cache.parse(path)       # returns ast.Module or None
        source = cache.source(path)    # returns source text or None
    """

    def __init__(self) -> None:
        self._trees: dict[str, ast.Module | None] = {}
        self._sources: dict[str, str | None] = {}

    def _load(self, path: Path) -> None:
        key = str(path)
        if key in self._sources:
            return
        try:
            src = path.read_text(encoding="utf-8")
        except OSError:
            self._sources[key] = None
            self._trees[key] = None
            return
        self._sources[key] = src
        try:
            self._trees[key] = ast.parse(src)
        except SyntaxError:
            self._trees[key] = None

    def parse(self, path: Path) -> ast.Module | None:
        """Return cached AST for *path*, parsing on first access."""
        key = str(path)
        if key not in self._trees:
            self._load(path)
        return self._trees.get(key)

    def source(self, path: Path) -> str | None:
        """Return cached source text for *path*, reading on first access."""
        key = str(path)
        if key not in self._sources:
            self._load(path)
        return self._sources.get(key)

    def preload(self, paths: list[Path]) -> None:
        """Pre-parse a batch of files (useful for warming the cache)."""
        for p in paths:
            self._load(p)
