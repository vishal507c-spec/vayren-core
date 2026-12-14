"""Wrong-language change gate (hard gate, no advisory PASS).

Fails when a change adds an undeclared third-party import or adds a
Python file in a Rust-owned domain without a retention entry. Standard
library, first-party chapter roots and declared ``pyproject`` dependencies
(including dev/test tooling) pass. Test files inherit their parent
module's language and are exempt from retention.

Without a git checkout the gate degrades instead of erroring: it warns and
scans the whole working tree, so a source archive is still checked. CI always
has git, so the diff-scoped path there is unchanged.

Usage: python tools/validate_architecture_gate.py [--ref HEAD] [--json]
Exit: 0 PASS (warnings allowed), 1 FAIL, 2 ERROR.
"""

from __future__ import annotations

import argparse
import ast
import importlib.metadata
import json
import re
import subprocess
import sys
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent

FIRST_PARTY_ROOTS = frozenset(
    {
        "app",
        "core",
        "data",
        "market",
        "strategy",
        "backtest",
        "risk",
        "execution",
        "broker",
        "remote",
        "tools",
        "conftest",
    }
)

# Conventional test tooling. NOT a blanket exemption any more: a file may only
# import one of these when its distribution is declared in pyproject
# (dev-deps or an extra) — otherwise the import is a FAIL, because CI would
# install an environment the project never asked for.
TEST_TOOLING = frozenset({"pytest", "hypothesis", "faker", "anyio", "coverage"})

# Directories never scanned when the gate degrades to a working-tree walk.
SCAN_SKIP_DIRS = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "__pycache__",
        ".ruff_cache",
        ".pytest_cache",
        ".mypy_cache",
        ".pyright",
        "node_modules",
        "target",
        "dist",
        "build",
        "htmlcov",
        ".forensics",
        ".context_cache",
        ".repo_index",
    }
)


@dataclass
class Violation:
    file: str
    rule: str
    message: str


@dataclass
class GateReport:
    verdict: str = "PASS"
    files_checked: int = 0
    violations: list[Violation] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    details: list[str] = field(default_factory=list)
    debt_created: int = 0

    def to_dict(self) -> dict:
        return {
            "verdict": self.verdict,
            "files_checked": self.files_checked,
            "violations": [v.__dict__ for v in self.violations],
            "warnings": self.warnings,
            "details": self.details,
            "debt_created": self.debt_created,
        }


# NEW LANGUAGE = DENIED (Phase 3 governance). Programming-language extensions
# outside this allowed set fail the gate when introduced as new/changed files.
# Data/config/doc extensions are not languages and always pass; extensionless
# paths (Makefile, LICENSE) pass. Diff-scoped, so the existing tree is
# unaffected — only newly introduced languages trip it.
ALLOWED_LANGUAGE_EXTENSIONS = frozenset({".py", ".rs", ".slint"})

# Known programming-language extensions that are NOT authorized in this repo.
# Anything here as a new/changed file is an unapproved language introduction
# (Phase 3 §2/§5: explicit allowlist change + validator update required first).
UNAUTHORIZED_LANGUAGE_EXTENSIONS = frozenset(
    {
        ".js",
        ".jsx",
        ".mjs",
        ".cjs",
        ".ts",
        ".tsx",
        ".vue",
        ".svelte",
        ".go",
        ".java",
        ".kt",
        ".kts",
        ".scala",
        ".cs",
        ".rb",
        ".php",
        ".swift",
        ".dart",
        ".r",
        ".jl",
        ".lua",
        ".pl",
        ".zig",
        ".nim",
        ".c",
        ".h",
        ".cpp",
        ".hpp",
        ".cc",
        ".cxx",
        # Script shells: a .sh/.ps1/.bat/.cmd entry point is an executable
        # program outside the allowlist just as much as a .go file is.
        ".sh",
        ".bash",
        ".zsh",
        ".ps1",
        ".psm1",
        ".bat",
        ".cmd",
        # Prebuilt binaries: shipping a checked-in .dll/.exe/.jar reintroduces
        # a foreign runtime (and bypasses the Rust workspace) silently.
        ".dll",
        ".so",
        ".dylib",
        ".exe",
        ".jar",
    }
)


def check_new_file_extension(rel: str) -> Violation | None:
    """Pure new-language guard (Phase 3 §2/§5): unauthorized programming-language
    extension on a new/changed file → Violation; allowed language, data/config/
    doc extension, or extensionless path → None (no false positives)."""
    suffix = Path(rel).suffix.lower()
    if not suffix or suffix in ALLOWED_LANGUAGE_EXTENSIONS:
        return None
    if suffix in UNAUTHORIZED_LANGUAGE_EXTENSIONS:
        return Violation(
            file=rel,
            rule="unauthorized-language",
            message=(
                f"new file uses unauthorized programming language ({suffix}). "
                "Allowed languages: Python (.py), Rust (.rs), Slint (.slint). "
                "A new language needs an explicit allowlist change first."
            ),
        )
    return None


def _git_available() -> bool:
    """Is this a git work tree we can diff against? (never raises)"""
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--is-inside-work-tree"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return False
    return proc.returncode == 0 and proc.stdout.strip() == "true"


def _git_changed(ref: str) -> tuple[list[str], list[str]]:
    """Changed-tracked and untracked .py files (repo-relative posix)."""

    def run(*args: str) -> str:
        proc = subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
        return proc.stdout

    tracked = [
        line for line in run("diff", "--name-only", ref).splitlines() if line.endswith(".py")
    ]
    untracked = [
        line
        for line in run("ls-files", "--others", "--exclude-standard").splitlines()
        if line.endswith(".py")
    ]
    return tracked, untracked


def _git_changed_all(ref: str) -> list[str]:
    """All changed-tracked + untracked paths (any extension) for the
    new-language guard. Respects .gitignore via --exclude-standard."""

    def run(*args: str) -> str:
        proc = subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
        return proc.stdout

    tracked = run("diff", "--name-only", ref).splitlines()
    untracked = run("ls-files", "--others", "--exclude-standard").splitlines()
    return tracked + untracked


_DEFAULT_GIT_CHANGED = _git_changed
_DEFAULT_GIT_CHANGED_ALL = _git_changed_all


def _git_status_porcelain() -> tuple[list[str], list[str], list[str]]:
    """Single git subprocess returning (tracked_py, untracked_py, all_changed)."""
    proc = subprocess.run(
        ["git", "status", "--porcelain=v1", "-uall"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git status failed: {proc.stderr.strip()}")
    tracked_py: list[str] = []
    untracked_py: list[str] = []
    all_changed: list[str] = []
    for raw in proc.stdout.splitlines():
        if len(raw) < 4:
            continue
        code = raw[:2]
        rel = raw[3:].strip().strip('"')
        if " -> " in rel:
            rel = rel.split(" -> ", 1)[1].strip().strip('"')
        if not rel:
            continue
        all_changed.append(rel)
        if rel.endswith(".py"):
            if code == "??":
                untracked_py.append(rel)
            else:
                tracked_py.append(rel)
    return tracked_py, untracked_py, all_changed


def _working_tree(*, python_only: bool) -> list[str]:
    """Repo-relative paths in the working tree (degraded, git-less mode)."""
    import os

    wanted = {".py"} if python_only else set()
    found: list[str] = []
    for dirpath, dirnames, filenames in os.walk(ROOT):
        dirnames[:] = [d for d in dirnames if d not in SCAN_SKIP_DIRS]
        for fname in filenames:
            if wanted and not fname.endswith(".py"):
                continue
            found.append((Path(dirpath) / fname).relative_to(ROOT).as_posix())
    return sorted(found)


def _declared_distributions() -> set[str]:
    """Normalized distribution names from pyproject dependencies."""
    import tomllib

    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    project = data.get("project", {})
    raw: list[str] = list(project.get("dependencies", []))
    for extra in project.get("optional-dependencies", {}).values():
        raw.extend(extra)

    def normalize(name: str) -> str:
        # Cut at the FIRST version operator so every PEP 440 form leaves the
        # bare distribution name: `>=`, `==`, `~=`, `===`, `!=`, `>`, `<`, and
        # an extras marker. A trailing-only strip would keep `pytest>=8.0`.
        head = re.split(r"[\s<>=!~\[]", name.split(";")[0].strip(), maxsplit=1)[0]
        return head.strip().lower().replace("_", "-").replace(".", "-")

    return {normalize(item) for item in raw if normalize(item)}


def _load_policy() -> tuple[list[dict], dict]:
    policy_path = ROOT / "docs" / "ownership_policy.json"
    retention_path = ROOT / "docs" / "language_retention.json"
    policy = json.loads(policy_path.read_text(encoding="utf-8"))
    retention = json.loads(retention_path.read_text(encoding="utf-8"))
    return policy.get("rules", []), retention.get("files", {})


def _required_language(rel: str, rules: list[dict]) -> str | None:
    """First-match ownership rule (exact same semantics as
    validate_language_ownership._classify_file: first rule whose prefix
    matches owns the path, unless the path falls under that rule's excluded
    subpaths — then no rule owns it. Test/AI files therefore never inherit
    their parent domain's required language."""
    for rule in rules:
        for prefix in rule.get("directory_prefixes", ()):
            if rel.startswith(prefix):
                excluded = rule.get("excluded_subpaths", ())
                if any(rel.startswith(sub) for sub in excluded):
                    return None
                return rule.get("required_language")
    return None


def _is_first_party_root(root: str, local_modules: set[str]) -> bool:
    """Pure check: stdlib, chapter roots, or a bare module name that resolves
    to a file inside tools/ (path-insertion imports in tests). Test tooling
    is NOT first-party: it is checked against the declared dependencies like
    any other distribution. Anything else needs a declared distribution
    (checked by the caller)."""
    return (
        not root
        or root in sys.stdlib_module_names
        or root in FIRST_PARTY_ROOTS
        or root in local_modules
    )


def check_changes(ref: str = "HEAD", *, cache: Any = None) -> GateReport:
    """Scan changed .py files for undeclared imports and unretained code."""
    report = GateReport()
    try:
        rules, retained = _load_policy()
        declared = _declared_distributions()
    except Exception as exc:  # noqa: BLE001
        report.verdict = "ERROR"
        report.details.append(str(exc))
        return report
    dist_map: Mapping[str, list[str]] | None = None
    # Repo-local bare modules (tools tooling imported by path-insertion in
    # tests, e.g. `from validate_architecture_gate import ...`) are first-party,
    # not third-party: resolve them against files actually present in tools/.
    local_modules = {path.stem for path in (ROOT / "tools").rglob("*.py")}
    # Package dirs under tools/ (e.g. `forensics`) are imported bare by the
    # tools' own tests via path insertion — they are first-party too.
    local_modules |= {
        path.parent.name
        for path in (ROOT / "tools").rglob("__init__.py")
        if path.parent.name.isidentifier() and path.parent.name != "tests"
    }
    has_git = _git_available()
    tracked: list[str] = []
    untracked: list[str] = []
    all_changed: list[str] = []
    if has_git:
        try:
            if (
                ref == "HEAD"
                and _git_changed is _DEFAULT_GIT_CHANGED
                and _git_changed_all is _DEFAULT_GIT_CHANGED_ALL
            ):
                tracked, untracked, all_changed = _git_status_porcelain()
            else:
                tracked, untracked = _git_changed(ref)
                all_changed = _git_changed_all(ref)
        except Exception as exc:  # noqa: BLE001
            report.warnings.append(f"git diff unavailable ({exc}); scanning the working tree")
            has_git = False
    if not has_git:
        # Degraded mode: no ERROR exit. The gate still checks the whole tree,
        # it simply cannot tell new files from pre-existing ones, so the
        # new-file retention rule is skipped instead of guessing.
        report.warnings.append(
            "no git work tree: scanning the entire working tree; the diff-scoped "
            "new-file checks are skipped (degraded mode, exit code unaffected)"
        )
        tracked = _working_tree(python_only=True)
        untracked = []
        all_changed = _working_tree(python_only=False)
    for rel in all_changed:
        if not (ROOT / rel).is_file():
            continue
        violation = check_new_file_extension(rel)
        if violation is not None:
            report.verdict = "FAIL"
            report.violations.append(violation)
            report.files_checked += 1
    changed = [(path, False) for path in tracked] + [(path, True) for path in untracked]
    for rel, is_new in changed:
        path = ROOT / rel
        if not path.is_file():
            continue
        report.files_checked += 1
        try:
            tree = (
                cache.parse(path)
                if cache is not None
                else ast.parse(path.read_text(encoding="utf-8"))
            )
        except (OSError, SyntaxError) as exc:
            report.verdict = "ERROR"
            report.details.append(f"{rel}: cannot parse ({exc})")
            continue
        if tree is None:
            report.verdict = "ERROR"
            report.details.append(f"{rel}: cannot parse")
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                if node.level:
                    continue  # relative import: first-party by construction
                modules_in_node = [node.module or ""]
            elif isinstance(node, ast.Import):
                modules_in_node = [alias.name for alias in node.names if alias.name]
            else:
                continue
            violated = False
            for module in modules_in_node:
                root = module.split(".")[0]
                if _is_first_party_root(root, local_modules):
                    continue
                norm_root = root.lower().replace("_", "-")
                if norm_root in declared:
                    continue
                if dist_map is None:
                    try:
                        loaded_map: Mapping[str, list[str]] = (
                            importlib.metadata.packages_distributions()
                        )
                    except Exception:  # noqa: BLE001
                        loaded_map = {}
                    dist_map = loaded_map
                providers = dist_map.get(root, [])
                if any(d.lower().replace("_", "-") in declared for d in providers):
                    continue
                if root in TEST_TOOLING:
                    report.verdict = "FAIL"
                    report.violations.append(
                        Violation(
                            file=rel,
                            rule="undeclared-test-tooling",
                            message=(
                                f"test tooling '{root}' is not declared in pyproject "
                                "dev-dependencies; add it to [project.optional-dependencies].dev"
                            ),
                        )
                    )
                    violated = True
                    break
                report.verdict = "FAIL"
                report.violations.append(
                    Violation(
                        file=rel,
                        rule="undeclared-third-party-import",
                        message=f"third-party import not declared in pyproject: {module}",
                    )
                )
                violated = True
                break
            if violated:
                break
        if not is_new or "/tests/" in rel.replace("\\", "/"):
            continue
        required = _required_language(rel.replace("\\", "/"), rules)
        if required in ("RUST", "RUST_SLINT") and rel.replace("\\", "/") not in retained:
            report.verdict = "FAIL"
            report.violations.append(
                Violation(
                    file=rel,
                    rule="unretained-rust-domain",
                    message=(
                        f"new file in {required}-owned domain without a "
                        "language_retention.json entry"
                    ),
                )
            )
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate change language ownership")
    parser.add_argument("--ref", default="HEAD")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    report = check_changes(ref=args.ref)
    if args.json:
        print(json.dumps(report.to_dict(), indent=2, sort_keys=True))
    elif report.verdict == "PASS":
        print(f"Architecture gate PASSED ({report.files_checked} files checked)")
        for warning in report.warnings[:20]:
            print(f"  warn: {warning}")
        if report.debt_created:
            print(f"  migration debt created: +{report.debt_created} definitions")
    elif report.verdict == "ERROR":
        print("Architecture gate ERROR:")
        for detail in report.details:
            print(f"  - {detail}")
        for warning in report.warnings[:20]:
            print(f"  warn: {warning}")
    else:
        print("Architecture gate FAILED:")
        for violation in report.violations:
            print(f"  - {violation.file}: [{violation.rule}] {violation.message}")
        for warning in report.warnings[:20]:
            print(f"  warn: {warning}")
    return {"PASS": 0, "FAIL": 1}.get(report.verdict, 2)


if __name__ == "__main__":
    sys.exit(main())
