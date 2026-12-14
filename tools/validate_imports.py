"""Validate import rules across the repository.

Domains live under src/ after Phase 5 migration.
Files under docs are excluded.
"""

import argparse
import ast
import json
import os
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent

EXCLUDED_TOP_DIRS = {"docs"}

# Broker/vendor SDKs may only be imported inside the isolated provider
# packages that own them (relative to repo root). Anywhere else —
# strategy, risk, execution, chart, app included — is a layering violation:
# Strategy → SDK and Risk → SDK are FORBIDDEN.
# M7: ``src/broker/adapters/`` is the future SDK boundary (M5 adapter
# move target). SDK code has NOT moved there yet — the entry documents the
# intended boundary so a stray SDK import under broker adapters stays
# legal by design while any SDK import anywhere else still fails.
SDK_ALLOWLIST_PREFIXES = ("src/broker/providers/",)
SDK_DENYLIST = {"kiteconnect"}

NETWORK_ALLOWLIST_PREFIXES = ("src/broker/providers/", "src/broker/common/")
NETWORK_DENYLIST = {"kiteconnect", "httpx", "requests", "websockets", "websocket"}


# Legacy snapshot excluded from shipment/validation (same precedent as the
# ruff extend-exclude): historical vendor drafts, never imported by product.
NETWORK_EXCLUDED_PREFIXES = ("99_archive/",)

# Domains that should only import from lib/ and immediate upstream.
# ``broker`` (UBL) consumes nothing but itself — it is a coordination
# boundary beside the product domains; ``data``/``execution`` shims and
# the ``app`` composition root may import it (design §4, §9-M3).
DOMAIN_DEPS: dict[str, set[str]] = {
    "app": {
        "core",
        "market",
        "chart",
        "data",
        "strategy",
        "backtest",
        "risk",
        "execution",
        "broker",
    },
    "core": set(),
    "market": {"core"},
    "chart": {"core", "market"},
    "data": {"core", "broker"},
    "strategy": {"core", "market"},
    "backtest": {"core", "market", "strategy"},
    "risk": {"core"},
    "execution": {"core", "market", "strategy", "risk", "broker"},
    "broker": set(),
    "remote": {"app", "broker", "data"},
}


def check_file_domain(filepath: Path) -> str | None:
    """Determine which domain a file belongs to, or None if it is excluded."""
    try:
        parts = filepath.relative_to(ROOT).parts
    except ValueError:
        return None
    if len(parts) < 2:
        return None
    if parts[0] in EXCLUDED_TOP_DIRS:
        return None
    # parts[0] is "src", parts[1] is the domain package name (e.g. "market")
    if parts[0] == "src" and parts[1] in DOMAIN_DEPS:
        return parts[1]
    return None


def _is_type_checking_guard(node: ast.If) -> bool:
    """True for ``if TYPE_CHECKING:`` / ``if typing.TYPE_CHECKING:`` blocks.

    Imports guarded this way create no runtime coupling (annotations only),
    so they are not runtime-dependency violations. Static checkers still see
    them; only the runtime layering rule ignores them.
    """
    test = node.test
    if isinstance(test, ast.Name) and test.id == "TYPE_CHECKING":
        return True
    return isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"


_STMT_FIELDS = ("body", "orelse", "finalbody", "handlers", "cases")


def _iter_runtime_imports(tree: ast.AST) -> Iterator[ast.stmt]:
    """Yield Import/ImportFrom nodes, skipping TYPE_CHECKING-guarded blocks."""
    stack: list[tuple[ast.AST, bool]] = [(tree, False)]
    while stack:
        node, in_tc = stack.pop()
        if isinstance(node, ast.If) and _is_type_checking_guard(node):
            stack.extend((child, True) for child in node.body)
            stack.extend((child, in_tc) for child in node.orelse)
            continue
        if isinstance(node, (ast.Import, ast.ImportFrom)) and not in_tc:
            yield node
            continue
        for field in _STMT_FIELDS:
            children = getattr(node, field, None)
            if isinstance(children, list):
                stack.extend((child, in_tc) for child in children)


def _iter_all_imports(tree: ast.AST) -> Iterator[ast.Import | ast.ImportFrom]:
    """Yield every Import/ImportFrom statement node without walking expressions."""
    stack: list[ast.AST] = [tree]
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            yield node
            continue
        for field in _STMT_FIELDS:
            children = getattr(node, field, None)
            if isinstance(children, list):
                stack.extend(children)


def _collect_py_files() -> list[Path]:
    skip = {
        ".git",
        "target",
        ".venv",
        "venv",
        "__pycache__",
        "node_modules",
        ".pytest_cache",
        ".ruff_cache",
        "docs",
        "99_archive",
        "90_brain",
    }
    py_files = []
    for dirpath, dirnames, filenames in os.walk(ROOT):
        dirnames[:] = [d for d in dirnames if d not in skip]
        for f in filenames:
            if f.endswith(".py"):
                py_files.append(Path(dirpath) / f)
    return py_files


_ALL_FORBIDDEN_IMPORTS = frozenset(SDK_DENYLIST | NETWORK_DENYLIST | set(DOMAIN_DEPS))
_NON_ASCII_RE = re.compile(r"[^\x00-\x7f]+")


def _has_unicode_alpha(source: str) -> bool:
    return not source.isascii() and any(
        ch.isalpha() for chunk in _NON_ASCII_RE.findall(source) for ch in chunk
    )


def run(argv: list[str] | None = None, *, cache: Any = None) -> tuple[int, str]:
    parser = argparse.ArgumentParser(description="Validate import rules across the repository")
    parser.add_argument("--json", action="store_true", help="print a JSON summary instead of text")
    parser.add_argument(
        "--files", nargs="*", default=None, help="restrict check to explicit repo-relative paths"
    )
    args = parser.parse_args(argv)
    errors: list[str] = []
    if args.files is not None:
        py_files = [ROOT / f for f in args.files if f.endswith(".py") and (ROOT / f).is_file()]
    else:
        py_files = cache.py_files(ROOT) if cache is not None else _collect_py_files()
    for pyfile in py_files:
        is_test = "test" in pyfile.name or pyfile.parent.name == "tests"
        if is_test:
            continue
        domain = check_file_domain(pyfile)
        try:
            rel = pyfile.relative_to(ROOT).as_posix()
        except ValueError:
            continue
        if rel.startswith("docs/"):
            continue
        if cache is not None:
            source = cache.source(pyfile)
            if source is None:
                continue
        else:
            try:
                source = pyfile.read_text(encoding="utf-8")
            except OSError:
                continue
        if "import" not in source:
            continue
        need_domain_parse = domain is not None
        has_candidate = _has_unicode_alpha(source) or any(
            tok in source for tok in _ALL_FORBIDDEN_IMPORTS
        )
        if not need_domain_parse and not has_candidate:
            continue
        if cache is not None:
            tree = cache.parse(pyfile)
            if tree is None:
                if domain is not None and cache.has_syntax_error(pyfile):
                    errors.append(f"Syntax error: {pyfile}")
                continue
        else:
            try:
                tree = ast.parse(source)
            except SyntaxError:
                if domain is not None:
                    errors.append(f"Syntax error: {pyfile}")
                continue
        if not has_candidate:
            continue

        check_sdk = not rel.startswith(SDK_ALLOWLIST_PREFIXES)
        check_net = not rel.startswith(NETWORK_ALLOWLIST_PREFIXES) and not rel.startswith(
            NETWORK_EXCLUDED_PREFIXES
        )

        if check_sdk or check_net:
            for node in _iter_all_imports(tree):
                names: list[str] = []
                if isinstance(node, ast.Import):
                    names = [a.name.split(".")[0] for a in node.names]
                elif node.module:
                    names = [node.module.split(".")[0]]
                if check_sdk:
                    for top in names:
                        if top in SDK_DENYLIST:
                            errors.append(
                                f"{pyfile}:{node.lineno}: broker SDK import {top!r} outside "
                                f"isolated provider packages"
                            )
                if check_net:
                    for top in names:
                        if top in NETWORK_DENYLIST:
                            errors.append(
                                f"{pyfile}:{node.lineno}: broker network import {top!r} outside "
                                f"adapter/transport boundary (Core → UBL → Adapter → Network)"
                            )
        if domain is None:
            continue
        lines = source.splitlines()
        allowed_imports = DOMAIN_DEPS.get(domain, set())
        for node in _iter_runtime_imports(tree):
            stmt = lines[node.lineno - 1].strip() if 0 < node.lineno <= len(lines) else ""
            if isinstance(node, ast.Import):
                for alias in node.names:
                    parts = alias.name.split(".")
                    if (
                        parts[0] in DOMAIN_DEPS
                        and parts[0] != domain
                        and parts[0] not in allowed_imports
                    ):
                        errors.append(
                            f"{pyfile}:{node.lineno}: imports {alias.name} "
                            f"(not allowed from {domain}) | {stmt}"
                        )
            elif (
                isinstance(node, ast.ImportFrom)
                and node.module
                and node.module.split(".")[0] in DOMAIN_DEPS
                and node.module.split(".")[0] != domain
                and node.module.split(".")[0] not in allowed_imports
            ):
                errors.append(
                    f"{pyfile}:{node.lineno}: imports {node.module} "
                    f"(not allowed from {domain}) | {stmt}"
                )
    if args.json:
        return (1 if errors else 0), (
            json.dumps({"ok": not errors, "error_count": len(errors), "errors": errors}) + "\n"
        )
    if errors:
        out = ["Import validation FAILED:", *(f"  - {e}" for e in errors)]
        return 1, "\n".join(out) + "\n"
    return 0, "Import validation PASSED\n"


def main(argv: list[str] | None = None) -> int:
    rc, output = run(argv)
    print(output, end="")
    return rc


if __name__ == "__main__":
    exit(main())
