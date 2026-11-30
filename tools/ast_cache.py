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
import threading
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
    """Thread-safe scan/read/parse-once cache for Python files and AST trees.

    File reads and ``ast.parse`` are lazy: ``source(path)`` only reads text,
    while ``parse(path)`` parses the AST on first demand and shares the result
    across validators in the same run.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._path_locks: dict[str, threading.Lock] = {}
        self._py_files: dict[str, list[Path]] = {}
        self._sources: dict[str, str | None] = {}
        self._trees: dict[str, ast.Module | None] = {}
        self._syntax_errors: dict[str, bool] = {}

    @staticmethod
    def _norm_key(path: Path) -> str:
        return os.path.normpath(os.fspath(path))

    def _key_lock(self, kind: str, key: str) -> threading.Lock:
        lock_key = f"{kind}:{key}"
        with self._lock:
            lock = self._path_locks.get(lock_key)
            if lock is None:
                lock = threading.Lock()
                self._path_locks[lock_key] = lock
            return lock

    def py_files(self, root: Path = ROOT) -> list[Path]:
        """Collect and cache sorted ``.py`` paths under *root* once."""
        root_key = str(root.resolve())
        with self._lock:
            cached = self._py_files.get(root_key)
        if cached is not None:
            return cached
        with self._key_lock("walk", root_key):
            with self._lock:
                cached = self._py_files.get(root_key)
            if cached is not None:
                return cached
            collected = collect_py_files(root)
            with self._lock:
                self._py_files[root_key] = collected
                return collected

    def _read_source(self, path: Path) -> str | None:
        key = self._norm_key(path)
        with self._lock:
            if key in self._sources:
                return self._sources[key]
        with self._key_lock("src", key):
            with self._lock:
                if key in self._sources:
                    return self._sources[key]
            try:
                src: str | None = path.read_text(encoding="utf-8")
            except OSError:
                src = None
            with self._lock:
                self._sources[key] = src
                return src

    def _parse_tree(self, path: Path) -> tuple[ast.Module | None, bool]:
        key = self._norm_key(path)
        with self._lock:
            if key in self._trees:
                return self._trees[key], self._syntax_errors.get(key, False)
        src = self._read_source(path)
        with self._key_lock("ast", key):
            with self._lock:
                if key in self._trees:
                    return self._trees[key], self._syntax_errors.get(key, False)
            if src is None:
                tree: ast.Module | None = None
                bad_syntax = False
            else:
                try:
                    tree = ast.parse(src)
                    bad_syntax = False
                except SyntaxError:
                    tree = None
                    bad_syntax = True
            with self._lock:
                self._trees[key] = tree
                self._syntax_errors[key] = bad_syntax
                return tree, bad_syntax

    def parse(self, path: Path) -> ast.Module | None:
        """Return cached AST for *path*, parsing lazily on first demand."""
        tree, _ = self._parse_tree(path)
        return tree

    def has_syntax_error(self, path: Path) -> bool:
        """Return True iff *path* exists cleanly on disk and fails ``ast.parse``."""
        _, bad_syntax = self._parse_tree(path)
        return bad_syntax

    def source(self, path: Path) -> str | None:
        """Return cached source text for *path*, reading lazily without parsing."""
        return self._read_source(path)

    def preload(self, paths: list[Path]) -> None:
        """Pre-read and parse a batch of files."""
        for p in paths:
            self._parse_tree(p)
