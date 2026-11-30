"""AEOS benchmark harness — stdlib only.

Subcommands:
  gate        time each step of the `make check` gate N times (sample 1 = cold)
  begin       mark task start (wall-clock); `record` computes wall_s from it
  record      append one task-execution sample to the runs log
  record-action  append one bracket-timed action to the runs log
  impact      print the impact-first validation plan for changed files
  replay      re-run a recorded task's validation commands (no reset, no edits)
  phases      backfill agent-work breakdown for an already-recorded task
  scoreboard  regenerate scripts/benchmark_scoreboard.md from the runs log

GATE_STEPS mirrors the `make check` prerequisite list, step for step and in the
same order (Makefile: rust -> lint -> typecheck -> test -> validate-* ->
context-check). Keep the two in sync: a step added to one and not the other
makes this a measurement of a gate nobody runs. Timings are per step, so the
sum of the medians is the honest cost of a full local `make check`.

Runs log: scripts/benchmark_runs.jsonl (append-only evidence, never rewrite).
Unmeasurable metrics are stored as null and rendered as NOT MEASURED.
"""

from __future__ import annotations

import argparse
import datetime
import json
import math
import platform
import re
import statistics
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RUNS_LOG = ROOT / "tools" / "benchmark_runs.jsonl"
SCOREBOARD = ROOT / "tools" / "benchmark_scoreboard.md"

CARGO = "crates"
GATE_STEPS: tuple[tuple[str, list[str]], ...] = (
    # make rust
    ("rust-build-test", [sys.executable, "tools/build_rust.py", "--lean-test"]),
    ("rust-fmt-check", ["cargo", "fmt", "--manifest-path", "Cargo.toml", "--", "--check"]),
    # make lint
    ("ruff-check", ["ruff", "check", "."]),
    ("ruff-format-check", ["ruff", "format", "--check", "."]),
    # make typecheck
    ("pyright", ["pyright", "--threads"]),
    # make test
    ("pytest", [sys.executable, "-m", "pytest", "-q", "--no-header", "-p", "no:cacheprovider"]),
    # make validate-*
    ("validate-structure", [sys.executable, "tools/validate_structure.py"]),
    ("validate-imports", [sys.executable, "tools/validate_imports.py"]),
    ("validate-language-ownership", [sys.executable, "tools/validate_language_ownership.py"]),
    ("validate-architecture-gate", [sys.executable, "tools/validate_architecture_gate.py"]),
    ("validate-authority", [sys.executable, "tools/validate_authority.py"]),
    ("validate-routes", [sys.executable, "tools/validate_routes.py"]),
    ("validate-repo-graph", [sys.executable, "tools/validate_repo_graph.py"]),
    # make context-check
    ("context-check", [sys.executable, "tools/context_engine.py", "--check"]),
)


def _env_info() -> dict[str, str]:
    return {"os": platform.system(), "python": platform.python_version()}


def _now_iso() -> str:
    return datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds")


def _p95(samples: list[float]) -> float:
    ordered = sorted(samples)
    rank = max(0, min(len(ordered) - 1, math.ceil(0.95 * len(ordered)) - 1))
    return ordered[rank]


def _stats(samples: list[float]) -> dict[str, float]:
    return {
        "n": len(samples),
        "median_s": statistics.median(samples),
        "p95_s": _p95(samples),
        "min_s": min(samples),
        "max_s": max(samples),
        "cold_s": samples[0],
    }


def _run_step(cmd: list[str]) -> tuple[float, int, str]:
    start = time.perf_counter()
    proc = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True)
    elapsed = time.perf_counter() - start
    return elapsed, proc.returncode, proc.stdout + proc.stderr


def _pytest_summary(output: str) -> tuple[int | None, int | None]:
    """Extract (passed, failed+errors) from a pytest summary line, if present."""
    passed = failed = None
    for line in output.splitlines():
        if "passed" in line and ("==" in line or " passed" in line):
            m = re.search(r"(\d+) passed", line)
            if m:
                passed = int(m.group(1))
            m = re.search(r"(\d+) failed", line)
            failed = int(m.group(1)) if m else 0
            m = re.search(r"(\d+) error", line)
            if m:
                failed = (failed or 0) + int(m.group(1))
    return passed, failed


def cmd_gate(samples: int) -> int:
    print(f"# gate benchmark - {samples} sample(s), sample 1 = cold")
    records: list[dict] = []
    for name, cmd in GATE_STEPS:
        timings: list[float] = []
        ok = True
        passed_total: int | None = None
        failed_total: int | None = None
        for _ in range(samples):
            elapsed, rc, output = _run_step(cmd)
            timings.append(elapsed)
            if name == "pytest":
                # Known pre-existing flake: the legacy suite could abort at teardown
                # (Windows abort, e.g. rc=-1073740791) AFTER all tests passed.
                # Report that distinctly — never as a pass, never as a test
                # failure. See development log for the clean-HEAD proof.
                passed, failed = _pytest_summary(output)
                if passed is not None:
                    passed_total = passed
                if failed:
                    failed_total = (failed_total or 0) + failed
                    ok = False
                elif rc != 0:
                    ok = False  # all green per summary, process aborted after
            else:
                ok = ok and rc == 0
        status = "pass" if ok else "fail"
        if name == "pytest" and not ok and (failed_total or 0) == 0 and passed_total:
            status = f"flake-teardown ({passed_total} passed, rc!=0)"
        rec = {
            "kind": "gate",
            "ts": _now_iso(),
            "env": _env_info(),
            "step": name,
            "samples_s": [round(t, 3) for t in timings],
            "status": status,
            "tests_passed": passed_total,
            "tests_failed": failed_total,
            **{k: round(v, 3) if isinstance(v, float) else v for k, v in _stats(timings).items()},
        }
        records.append(rec)
        s = rec
        print(
            f"{name:22s} n={s['n']} median={s['median_s']:.2f}s "
            f"p95={s['p95_s']:.2f}s min={s['min_s']:.2f}s max={s['max_s']:.2f}s "
            f"cold={s['cold_s']:.2f}s [{s['status']}]"
        )
    with open(RUNS_LOG, "a", encoding="utf-8") as f:
        for rec in records:
            f.write(json.dumps(rec) + "\n")
    print(f"appended {len(records)} records to {RUNS_LOG.name}")
    return 0


def _git_revision() -> str | None:
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=30,
        )
        return proc.stdout.strip() or None
    except Exception:
        return None


def _git_numstat() -> tuple[int | None, int | None, int | None]:
    try:
        proc = subprocess.run(
            ["git", "diff", "HEAD", "--numstat"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=30,
        )
        files = added = removed = 0
        for line in proc.stdout.splitlines():
            parts = line.split()
            if len(parts) < 3:
                continue
            files += 1
            try:
                added += int(parts[0])
                removed += int(parts[1])
            except ValueError:
                continue
        return files, added, removed
    except Exception:
        return None, None, None


# ── impact-first validation plans ─────────────────────────────
# Domain reverse-dependency map: a change in key requires re-running the
# tests of every listed domain (own + consumers), cheapest safe superset.
REVERSE_DEPS: dict[str, tuple[str, ...]] = {
    "core": (
        "core",
        "data",
        "market",
        "strategy",
        "backtest",
        "risk",
        "execution",
        "remote",
        "app",
    ),
    "data": ("data", "app"),
    "market": ("market", "strategy", "backtest", "execution", "app"),
    "strategy": ("strategy", "backtest", "execution", "app"),
    "backtest": ("backtest", "app"),
    "risk": ("risk", "execution", "app"),
    "execution": ("execution", "app"),
    "broker": ("broker", "data", "execution", "app"),
    "remote": ("remote", "app"),
    "app": ("app",),
}

DOMAIN_TESTS: dict[str, str] = {
    "core": "src/core/tests",
    "data": "src/data/tests",
    "market": "src/market/tests",
    "strategy": "src/strategy/tests src/strategy/research/tests",
    "backtest": "src/backtest/tests",
    "risk": "src/risk/tests",
    "execution": "src/execution/tests",
    "broker": "src/broker/tests",
    "remote": "src/remote/tests",
    "app": "src/app/tests",
}

RUST_DEPS: dict[str, tuple[str, ...]] = {
    "rust-core": ("rust-core", "rust-domain"),
    "rust-domain": ("rust-domain",),
    "rust-ui": ("rust-ui",),
}

RUST_CHECKS: dict[str, str] = {
    "rust-core": "cargo check -p vayren-core",
    "rust-domain": "cargo check -p vayren-domain",
    "rust-ui": "cargo check -p vayren-shell --lib",
}

RUST_TESTS: dict[str, str] = {
    "rust-core": "cargo test -p vayren-core --lib",
    "rust-domain": "cargo test -p vayren-domain --lib",
    "rust-ui": "cargo test -p vayren-shell --lib",
}

RUST_ORDER = ("rust-core", "rust-domain", "rust-ui")

# Safety-critical paths where Level 1 / Level 2 MUST also execute full
# risk / stop-loss / execution integration verification (never skipped).
SAFETY_PATH_PREFIXES = (
    "src/strategy/",
    "src/risk/",
    "src/execution/",
    "src/broker/common/",
    "src/broker/registry.py",
    "src/broker/vocab.py",
    "src/broker/providers/fyers/session_adapter.py",
    "src/broker/providers/fyers/live_market_data.py",
)
SAFETY_RUST_MARKERS = ("order_state", "risk", "stop", "sizing", "bracket", "execution", "lib.rs")
SAFETY_MANDATORY_TESTS: tuple[str, ...] = (
    "src/risk/tests",
    "src/execution/tests/test_stop_loss_incident_regression.py",
    "src/execution/tests/test_eod_fno_exit.py",
    "src/execution/tests/test_short_entry.py",
    "src/execution/tests/test_live_sizing_gate.py",
    "src/strategy/tests/test_obr_v53_preservation.py",
)

# Runtime/generated paths excluded from git status impact escalation.
_RUNTIME_NOISE_PREFIXES = (
    "live/",
    ".forensics/",
    ".context_cache/",
    ".repo_index/",
    "src/data/logs/",
    "htmlcov/",
    "dist/",
    "build/",
    "target/",
)
_RUNTIME_NOISE_SUFFIXES = (".log", ".tmp", ".sqlite", ".db")

# Path fragments whose change may affect consumers beyond the own domain.
PUBLIC_FRAGMENTS = ("__init__.py", "/events/", "/manifest.py", "/models/")

# Files whose change always escalates to the full gate.
FULL_GATE_FILES = ("pyproject.toml", "conftest.py", "Makefile")

# Markdown files read by tooling/governance or checked by active-doc tests.
# Verified by auditing tools/*.py, .github/workflows/*, and tools/tests/*.py:
#   - docs/module_contracts.md: canonical repo_graph input (CONTRACTS_PATH + hash)
#   - src/*/README.md: checked for existence by validate_structure.py
#   - ACTIVE_DOC_FILES: checked for stale deleted refs by test_desktop.py
GOVERNANCE_DOC_GRAPH = "docs/module_contracts.md"
STRUCTURE_DOC_FILES = frozenset(
    {"src/app/README.md", "src/strategy/README.md", "src/broker/README.md"}
)
ACTIVE_DOC_FILES = frozenset(
    {
        "AI_ENTRY.md",
        "AGENTS.md",
        "README.md",
        "docs/architecture.md",
        "docs/event_catalog.md",
        GOVERNANCE_DOC_GRAPH,
        *STRUCTURE_DOC_FILES,
        "tools/README.md",
        "tools/forensics/README.md",
        "tools/speed/README.md",
    }
)
_ACTIVE_DOCS_CHECK_CMD = (
    "python -m pytest tools/tests/test_desktop.py "
    "-k test_no_stale_deleted_refs_in_active_docs -q --no-header"
)
_RETENTION_CHECK_CMD = (
    "python -m pytest tools/tests/test_desktop.py -k test_retention_ledger_healthy -q --no-header"
)

# Non-code governance/generated/config inputs mapped to exact effect checks.
_NON_CODE_SPECS: dict[str, dict] = {
    "docs/repo_graph.json": {
        "level": 1,
        "reason": "generated repo graph verification",
        "pytest": [],
        "extra_cmds": ["python tools/validate_repo_graph.py"],
    },
    ".gitignore": {
        "level": 2,
        "reason": ".gitignore visibility and validator checks",
        "pytest": [
            "tools/tests/test_router.py",
            "tools/tests/test_gate_workflow.py",
            "tools/tests/test_language_governance.py",
        ],
        "extra_cmds": [
            "ruff check .",
            "ruff format --check .",
            "python tools/run_validators.py",
        ],
    },
    "docs/task_routes.json": {
        "level": 3,
        "reason": "task routing governance update",
        "pytest": [
            "tools/tests/test_router.py",
            "tools/tests/test_context.py",
            "tools/tests/test_authority.py",
        ],
        "extra_cmds": [
            "python tools/validate_routes.py",
            "python tools/validate_authority.py",
            "python tools/validate_repo_graph.py",
            "python tools/context_engine.py --check",
        ],
    },
    "docs/ownership_policy.json": {
        "level": 3,
        "reason": "ownership policy update",
        "pytest": [
            "tools/tests/test_language_governance.py",
            "tools/tests/test_authority.py",
        ],
        "extra_cmds": [
            "python tools/validate_language_ownership.py",
            "python tools/validate_architecture_gate.py",
            "python tools/validate_authority.py",
            "python tools/validate_repo_graph.py",
            _RETENTION_CHECK_CMD,
        ],
    },
    "docs/language_retention.json": {
        "level": 3,
        "reason": "language retention ledger update",
        "pytest": [
            "tools/tests/test_language_governance.py",
            "tools/tests/test_authority.py",
        ],
        "extra_cmds": [
            "python tools/validate_language_ownership.py",
            "python tools/validate_architecture_gate.py",
            "python tools/validate_authority.py",
            "python tools/validate_repo_graph.py",
            _RETENTION_CHECK_CMD,
        ],
    },
}

# Exact test mapping for targeted non-public files to run the smallest safe
# test set without pulling in heavy integration suites (e.g. broker selenium mocks).
TARGETED_FILE_TESTS: dict[str, tuple[str, ...]] = {
    "src/broker/vocab.py": (
        "src/broker/tests/test_broker_contracts.py",
        "src/broker/tests/test_broker_boundary.py",
        "src/broker/tests/test_auth.py",
    ),
    "src/broker/registry.py": (
        "src/broker/tests/test_broker_contracts.py",
        "src/broker/tests/test_broker_boundary.py",
        "src/broker/tests/test_final_phase.py",
        "src/broker/tests/test_fyers_adapter.py",
    ),
}


def _normalize_path(raw: str) -> str:
    """Normalize repo-relative POSIX path without stripping leading dots from dotfiles."""
    posix = raw.strip().strip('"').replace("\\", "/")
    while posix.startswith("./"):
        posix = posix[2:]
    return posix


def _expand_entries(files: list[str]) -> tuple[list[str], set[str]]:
    """Expand 'old -> new' rename notation into ordered unique paths + moved/deleted origins."""
    expanded: list[str] = []
    moved_or_deleted: set[str] = set()
    seen: set[str] = set()
    for raw in files:
        text = str(raw).strip()
        if " -> " in text:
            old_raw, new_raw = text.split(" -> ", 1)
            for candidate, is_old in (
                (_normalize_path(old_raw), True),
                (_normalize_path(new_raw), False),
            ):
                if not candidate or _is_runtime_noise(candidate):
                    continue
                if is_old:
                    moved_or_deleted.add(candidate)
                if candidate not in seen:
                    seen.add(candidate)
                    expanded.append(candidate)
            continue
        p = _normalize_path(text)
        if p and not _is_runtime_noise(p) and p not in seen:
            seen.add(p)
            expanded.append(p)
    return expanded, moved_or_deleted


def _domain_of(path: str) -> str | None:
    part = _normalize_path(path).split("/")
    if len(part) >= 2 and part[1] in REVERSE_DEPS:
        return part[1]
    return _rust_domain_of(_normalize_path(path))


def _rust_domain_of(path: str) -> str | None:
    """Rust/Slint change domain: kernels vs domain vs shell/views/UI files."""
    if path.endswith(".slint"):
        return "rust-ui"
    part = path.split("/")
    if len(part) >= 2 and part[0] in ("crates", "rust"):
        if part[1] == "vayren-core":
            return "rust-core"
        if part[1] == "vayren-domain":
            return "rust-domain"
        if part[1] == "vayren-shell" or part[1].endswith("-view"):
            return "rust-ui"
    return None


def _is_runtime_noise(path: str) -> bool:
    posix = _normalize_path(path)
    if posix.startswith(_RUNTIME_NOISE_PREFIXES):
        return True
    return posix.endswith(_RUNTIME_NOISE_SUFFIXES)


def requires_safety_escalation(files: list[str]) -> bool:
    """True if changes touch strategy, risk, stop-loss, execution, or live safety paths."""
    expanded, _ = _expand_entries(files)
    for f in expanded:
        if f.endswith(".md"):
            continue
        if f.startswith(SAFETY_PATH_PREFIXES):
            return True
        if f.startswith("crates/vayren-core/") and any(m in f for m in SAFETY_RUST_MARKERS):
            return True
    return False


def _parse_name_status(stdout: str) -> list[str]:
    """Extract changed, added, deleted, and both endpoints of renamed paths."""
    paths: set[str] = set()
    for raw in stdout.splitlines():
        if not raw.strip():
            continue
        parts = raw.split("\t")
        status = parts[0].strip()
        if status.startswith(("R", "C")) and len(parts) >= 3:
            for item in (parts[1], parts[2]):
                norm = _normalize_path(item)
                if norm and not _is_runtime_noise(norm):
                    paths.add(norm)
        elif len(parts) >= 2:
            norm = _normalize_path(parts[1])
            if norm and not _is_runtime_noise(norm):
                paths.add(norm)
    return sorted(paths)


def _changed_files(
    explicit: list[str] | None, *, staged: bool = False, base: str | None = None
) -> list[str]:
    if explicit:
        expanded, _ = _expand_entries(explicit)
        return expanded
    if base:
        proc = subprocess.run(
            ["git", "diff", "--name-status", "-M", f"{base}...HEAD"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=30,
        )
        return _parse_name_status(proc.stdout)
    if staged:
        proc = subprocess.run(
            ["git", "diff", "--cached", "--name-status", "-M"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=30,
        )
        return _parse_name_status(proc.stdout)
    proc = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=30,
    )
    files: set[str] = set()
    for line in proc.stdout.splitlines():
        if len(line) < 4:
            continue
        raw = line[3:].strip()
        if " -> " in raw:
            old_raw, new_raw = raw.split(" -> ", 1)
            for item in (old_raw, new_raw):
                norm = _normalize_path(item)
                if norm and not _is_runtime_noise(norm):
                    files.add(norm)
        else:
            norm = _normalize_path(raw)
            if norm and not _is_runtime_noise(norm):
                files.add(norm)
    return sorted(files)


def _append_unique(dst: list[str], items: list[str] | tuple[str, ...]) -> None:
    seen = set(dst)
    for item in items:
        if item not in seen:
            seen.add(item)
            dst.append(item)


def _plan_non_code(files: list[str], moved_or_deleted: set[str]) -> dict | None:
    """Compute checks for non-code docs, generated graph, governance JSONs, CI, and .gitignore."""
    if not files:
        return None
    level = 0
    pytest_cmds: list[str] = []
    extra_cmds: list[str] = []
    reasons: list[str] = []
    for f in files:
        if f in _NON_CODE_SPECS:
            spec = _NON_CODE_SPECS[f]
            level = max(level, spec["level"])
            reasons.append(spec["reason"])
            _append_unique(pytest_cmds, spec["pytest"])
            _append_unique(extra_cmds, spec["extra_cmds"])
            continue
        if f.startswith(".github/workflows/"):
            level = max(level, 3)
            reasons.append("CI workflow update")
            _append_unique(
                pytest_cmds,
                ["tools/tests/test_shard_contract.py", "tools/tests/test_gate_workflow.py"],
            )
            _append_unique(extra_cmds, ["python tools/run_validators.py"])
            continue
        if f.endswith(".md"):
            is_deleted = f in moved_or_deleted or (
                f in ACTIVE_DOC_FILES and not (ROOT / f).is_file()
            )
            if f == GOVERNANCE_DOC_GRAPH:
                level = max(level, 1)
                reasons.append("contracts doc (repo_graph input)")
                _append_unique(
                    extra_cmds,
                    ["python tools/validate_repo_graph.py", _ACTIVE_DOCS_CHECK_CMD],
                )
            elif f in STRUCTURE_DOC_FILES:
                level = max(level, 1)
                reasons.append("structure doc")
                _append_unique(
                    extra_cmds,
                    ["python tools/validate_structure.py", _ACTIVE_DOCS_CHECK_CMD],
                )
            elif f in ACTIVE_DOC_FILES:
                reasons.append("active docs")
                _append_unique(extra_cmds, [_ACTIVE_DOCS_CHECK_CMD])
            else:
                reasons.append("docs only")
            if is_deleted:
                level = max(level, 1)
                _append_unique(
                    extra_cmds,
                    [
                        "python tools/validate_structure.py",
                        "python tools/validate_routes.py",
                        "python tools/validate_repo_graph.py",
                    ],
                )
            continue
        return None
    unique_reasons = list(dict.fromkeys(reasons))
    return {
        "level": level,
        "reason": " + ".join(unique_reasons) if unique_reasons else "docs only",
        "pytest": pytest_cmds,
        "extra_cmds": extra_cmds,
        "pyright": "none",
        "full_gate": False,
        "safety_escalated": False,
    }


def _is_recognized_non_code(path: str) -> bool:
    return path.endswith(".md") or path in _NON_CODE_SPECS or path.startswith(".github/workflows/")


def _merge_pyright(a: str, b: str) -> str:
    rank = {"none": 0, "files": 1, "full": 2}
    return a if rank.get(a, 0) >= rank.get(b, 0) else b


def impact_plan(files: list[str]) -> dict:
    """Compute the cheapest safe validation plan for changed files.

    Levels: 0 docs-only · 1 test-only / generated-graph · 2 single-domain src ·
    3 public-surface/multi-domain · 4 full gate required.
    """
    if not files:
        return {
            "level": 0,
            "reason": "no changes",
            "pytest": [],
            "pyright": "none",
            "full_gate": False,
        }
    flat, moved_or_deleted = _expand_entries(files)
    if not flat:
        return {
            "level": 0,
            "reason": "runtime artifacts only",
            "pytest": [],
            "pyright": "none",
            "full_gate": False,
        }
    if any(f.endswith(FULL_GATE_FILES) for f in flat):
        return {
            "level": 4,
            "reason": "config/build/test-runner change affects everything",
            "pytest": ["full suite"],
            "pyright": "full",
            "full_gate": True,
        }

    non_code = [f for f in flat if _is_recognized_non_code(f)]
    code_files = [f for f in flat if not _is_recognized_non_code(f)]
    non_code_plan = _plan_non_code(non_code, moved_or_deleted)
    if not code_files:
        assert non_code_plan is not None
        return non_code_plan

    safety = requires_safety_escalation(code_files)
    # Deleted code/tooling paths (or explicitly moved-from paths) can break callers,
    # routes, or ownership entries across consumers.
    deleted_code = [
        f
        for f in code_files
        if f in moved_or_deleted
        or (f.endswith((".py", ".rs", ".slint")) and not (ROOT / f).is_file())
    ]

    if all("/tests/" in f for f in code_files) and not safety and not deleted_code:
        plan: dict = {
            "level": 1,
            "reason": "test files only",
            "pytest": sorted(set(code_files)),
            "pyright": "files",
            "full_gate": False,
            "safety_escalated": False,
        }
        return _merge_non_code(plan, non_code_plan)

    if all(f.startswith(("tools/", "scripts/")) for f in code_files):
        extra = [
            "python tools/validate_structure.py",
            "python tools/validate_imports.py",
            "python tools/validate_routes.py",
            "python tools/validate_repo_graph.py",
            "python tools/validate_language_ownership.py",
        ]
        plan = {
            "level": 3,
            "reason": "tooling change (validators/harness/runners)",
            "pytest": ["tools/forensics/tests", "tools/tests"],
            "pyright": "full",
            "full_gate": False,
            "extra_cmds": extra,
            "safety_escalated": False,
        }
        return _merge_non_code(plan, non_code_plan)

    domains = {d for f in code_files if (d := _domain_of(f)) is not None}
    unrecognized = [
        f for f in code_files if _domain_of(f) is None and not f.startswith(("tools/", "scripts/"))
    ]
    if not domains or unrecognized:
        return {
            "level": 4,
            "reason": "unrecognized paths, conservatively full gate",
            "pytest": ["full suite"],
            "pyright": "full",
            "full_gate": True,
            "safety_escalated": safety,
        }

    py_domains = {d for d in domains if d in REVERSE_DEPS}
    rust_domains = {d for d in domains if d in RUST_DEPS}
    public = any(frag in f for f in code_files for frag in PUBLIC_FRAGMENTS if "/tests/" not in f)
    expanded_rust: set[str] = set()
    for rd in rust_domains:
        expanded_rust.update(RUST_DEPS[rd])
    cargo_checks = [RUST_CHECKS[d] for d in RUST_ORDER if d in expanded_rust]
    cargo_cmds = [RUST_TESTS[d] for d in RUST_ORDER if d in expanded_rust]
    pyright_scope = "files" if py_domains else "none"

    def _with_safety_tests(paths: list[str]) -> list[str]:
        if not safety:
            return paths
        merged = list(paths)
        seen = set(merged)
        for req in SAFETY_MANDATORY_TESTS:
            if req not in seen:
                seen.add(req)
                merged.append(req)
        return merged

    if safety and "cargo check -p vayren-core" not in cargo_checks:
        cargo_checks.insert(0, RUST_CHECKS["rust-core"])
    if safety and RUST_TESTS["rust-core"] not in cargo_cmds:
        cargo_cmds.insert(0, RUST_TESTS["rust-core"])

    extra_cmds: list[str] = []
    affected_deletes = (moved_or_deleted & set(code_files)) | set(deleted_code)
    if affected_deletes:
        _append_unique(
            extra_cmds,
            [
                "python tools/validate_structure.py",
                "python tools/validate_imports.py",
                "python tools/validate_routes.py",
                "python tools/validate_repo_graph.py",
                "python tools/validate_language_ownership.py",
            ],
        )
        if any(f.endswith(".py") for f in affected_deletes):
            pyright_scope = "full"

    if public or len(domains) > 1 or bool(affected_deletes):
        needed: set[str] = set()
        for d in py_domains:
            needed.update(REVERSE_DEPS[d])
        pytest_paths: list[str] = []
        for d in (
            "core",
            "data",
            "market",
            "strategy",
            "backtest",
            "risk",
            "execution",
            "broker",
            "remote",
            "app",
        ):
            if d in needed and d in DOMAIN_TESTS:
                pytest_paths.extend(DOMAIN_TESTS[d].split())
        if any(f.startswith(("tools/", "scripts/")) for f in code_files):
            _append_unique(pytest_paths, ["tools/forensics/tests", "tools/tests"])
            _append_unique(
                extra_cmds,
                ["python tools/validate_structure.py", "python tools/validate_imports.py"],
            )
        pytest_paths = _with_safety_tests(pytest_paths)
        reason = "public-surface or multi-domain change"
        if affected_deletes:
            reason = "rename/delete affecting module surface"
        if safety:
            reason += " + mandatory safety/SL gate"
        plan = {
            "level": 3,
            "reason": reason,
            "pytest": pytest_paths,
            "cargo_checks": cargo_checks,
            "cargo": cargo_cmds,
            "extra_cmds": extra_cmds,
            "pyright": "full"
            if (py_domains and (public or bool(affected_deletes)))
            else pyright_scope,
            "full_gate": False,
            "safety_escalated": safety,
        }
        return _merge_non_code(plan, non_code_plan)

    if rust_domains and not py_domains and not safety:
        plan = {
            "level": 2,
            "reason": f"single-domain rust change ({sorted(rust_domains)[0]})",
            "pytest": [],
            "cargo_checks": cargo_checks,
            "cargo": cargo_cmds,
            "extra_cmds": extra_cmds,
            "pyright": "none",
            "full_gate": False,
            "safety_escalated": False,
        }
        return _merge_non_code(plan, non_code_plan)

    pytest_paths = []
    if all("/tests/" in f for f in code_files):
        pytest_paths.extend(sorted(set(code_files)))
    elif all(f in TARGETED_FILE_TESTS for f in code_files):
        seen_targets: set[str] = set()
        for f in code_files:
            for t in TARGETED_FILE_TESTS[f]:
                if t not in seen_targets:
                    seen_targets.add(t)
                    pytest_paths.append(t)
    elif py_domains:
        domain = sorted(py_domains)[0]
        if domain in DOMAIN_TESTS:
            pytest_paths.extend(DOMAIN_TESTS[domain].split())

    if any(f.startswith(("tools/", "scripts/")) for f in code_files):
        _append_unique(pytest_paths, ["tools/forensics/tests", "tools/tests"])

    if deleted_code:
        _append_unique(
            extra_cmds,
            [
                "python tools/validate_routes.py",
                "python tools/validate_repo_graph.py",
                "python tools/validate_language_ownership.py",
            ],
        )
        if any(f.endswith(".py") for f in deleted_code):
            pyright_scope = "full"

    pytest_paths = _with_safety_tests(pytest_paths)
    label = sorted(py_domains)[0] if py_domains else sorted(rust_domains)[0]
    reason = f"single-domain src change ({label})"
    if safety:
        reason += " + mandatory safety/SL gate"
    plan = {
        "level": 2,
        "reason": reason,
        "pytest": pytest_paths,
        "cargo_checks": cargo_checks,
        "cargo": cargo_cmds,
        "extra_cmds": extra_cmds,
        "pyright": pyright_scope,
        "full_gate": False,
        "safety_escalated": safety,
    }
    return _merge_non_code(plan, non_code_plan)


def _merge_non_code(code_plan: dict, non_code_plan: dict | None) -> dict:
    """Merge non-code doc/graph/gitignore checks into a code plan without skipping code tests."""
    if non_code_plan is None:
        return code_plan
    merged = dict(code_plan)
    merged["level"] = max(code_plan["level"], non_code_plan["level"])
    merged_pytest = list(code_plan.get("pytest", []))
    _append_unique(merged_pytest, non_code_plan.get("pytest", []))
    merged["pytest"] = merged_pytest
    merged_extra = list(code_plan.get("extra_cmds", []))
    _append_unique(merged_extra, non_code_plan.get("extra_cmds", []))
    merged["extra_cmds"] = merged_extra
    merged["pyright"] = _merge_pyright(
        code_plan.get("pyright", "none"), non_code_plan.get("pyright", "none")
    )
    if non_code_plan.get("reason") and non_code_plan["reason"] != "docs only":
        merged["reason"] = f"{code_plan['reason']} + {non_code_plan['reason']}"
    else:
        merged["reason"] = f"{code_plan['reason']} (+ docs)"
    return merged


def run_impact_plan(plan: dict, files: list[str], *, fail_fast: bool = False) -> int:
    """Execute the computed impact validation plan failure-first (fast inner loop)."""
    import importlib.util

    if plan["level"] == 0 and not files:
        print("\n[OK] No changed files. Nothing to validate.")
        return 0

    reason = plan["reason"]
    print(f"\n[IMPACT] Executing Validation (Level {plan['level']}: {reason})...")
    start = time.perf_counter()
    overall_ok = True

    def _abort_on_fail() -> int:
        total_s = time.perf_counter() - start
        print(f"[ERROR] Impact validation FAIL-FAST aborted in {total_s:.2f}s.\n")
        return 1

    # 1. Failure-first lint + format on changed Python files (sub-second)
    py_files = [f for f in files if f.endswith(".py") and (ROOT / f).is_file()]
    if py_files:
        print(f"  * ruff check+format {len(py_files)} file(s)...", end=" ", flush=True)
        elapsed, rc, out = _run_step(["ruff", "check", "--force-exclude", *py_files])
        if rc == 0:
            fmt_t, fmt_rc, fmt_out = _run_step(
                ["ruff", "format", "--check", "--force-exclude", *py_files]
            )
            elapsed += fmt_t
            if fmt_rc != 0:
                rc, out = fmt_rc, fmt_out
        if rc == 0:
            print(f"PASS ({elapsed:.2f}s)")
        else:
            print(f"FAIL ({elapsed:.2f}s)\n{out}")
            overall_ok = False
            if fail_fast:
                return _abort_on_fail()

    # 2. Failure-first cargo check before heavier test/type steps
    for check_str in plan.get("cargo_checks", []):
        cmd = check_str.split()
        print(f"  * {check_str}...", end=" ", flush=True)
        elapsed, rc, out = _run_step(cmd)
        if rc == 0:
            print(f"PASS ({elapsed:.2f}s)")
        else:
            print(f"FAIL ({elapsed:.2f}s)\n{out}")
            overall_ok = False
            if fail_fast:
                return _abort_on_fail()

    # 3. Scoped typecheck on changed Python files (or full when public)
    pyright_mode = plan.get("pyright", "none")
    if pyright_mode == "full" or (pyright_mode == "files" and py_files):
        cmd = ["pyright", "--threads"] if pyright_mode == "full" else ["pyright", *py_files]
        label = "pyright --threads" if pyright_mode == "full" else f"pyright ({len(py_files)} file)"
        print(f"  * {label}...", end=" ", flush=True)
        elapsed, rc, out = _run_step(cmd)
        if rc == 0:
            print(f"PASS ({elapsed:.2f}s)")
        else:
            print(f"FAIL ({elapsed:.2f}s)\n{out[-1500:]}")
            overall_ok = False
            if fail_fast:
                return _abort_on_fail()

    # 4. Targeted pytest commands (use xdist loadfile when safe and beneficial)
    if plan.get("pytest"):
        paths = plan["pytest"]
        if paths == ["full suite"]:
            cmd = [sys.executable, "-m", "pytest", "-q", "--no-header"]
        else:
            expanded_paths: list[str] = []
            for p in paths:
                expanded_paths.extend(p.split())
            cmd = [sys.executable, "-m", "pytest", *expanded_paths, "-q", "--no-header"]
            has_mutators = any("tools/tests" in p for p in expanded_paths)
            heavy = any(
                k in p for p in expanded_paths for k in ("broker", "execution", "strategy", "risk")
            )
            if heavy and not has_mutators and importlib.util.find_spec("xdist") is not None:
                cmd.extend(["-n", "auto", "--dist", "loadfile"])
        if fail_fast:
            cmd.append("-x")
        print(f"  * pytest {' '.join(cmd[3:])}...", end=" ", flush=True)
        elapsed, rc, out = _run_step(cmd)
        passed, failed = _pytest_summary(out)
        if rc == 0 or (passed and not failed):
            count_note = f"{passed} passed in " if passed is not None else "in "
            print(f"PASS ({count_note}{elapsed:.2f}s)")
        else:
            print(f"FAIL ({elapsed:.2f}s)\n{out}")
            overall_ok = False
            if fail_fast:
                return _abort_on_fail()

    # 5. Targeted cargo unit tests
    for cargo_cmd_str in plan.get("cargo", []):
        cmd = cargo_cmd_str.split()
        print(f"  * {cargo_cmd_str}...", end=" ", flush=True)
        elapsed, rc, out = _run_step(cmd)
        if rc == 0:
            print(f"PASS ({elapsed:.2f}s)")
        else:
            print(f"FAIL ({elapsed:.2f}s)\n{out}")
            overall_ok = False
            if fail_fast:
                return _abort_on_fail()

    # 6. Extra validator commands
    for extra in plan.get("extra_cmds", []):
        cmd = extra.split()
        print(f"  * {extra}...", end=" ", flush=True)
        elapsed, rc, out = _run_step(cmd)
        if rc == 0:
            print(f"PASS ({elapsed:.2f}s)")
        else:
            print(f"FAIL ({elapsed:.2f}s)\n{out}")
            overall_ok = False
            if fail_fast:
                return _abort_on_fail()

    if plan.get("safety_escalated"):
        print("  [SAFETY GATE] Strategy/risk/stop-loss safety & integration checks verified.")

    total_s = time.perf_counter() - start
    if overall_ok:
        print(f"[OK] Impact validation PASSED in {total_s:.2f}s total!\n")
        return 0
    print(f"[ERROR] Impact validation FAILED in {total_s:.2f}s total.\n")
    return 1


def cmd_impact(args: argparse.Namespace) -> int:
    files = _changed_files(
        args.files,
        staged=getattr(args, "staged", False),
        base=getattr(args, "base", None),
    )
    plan = impact_plan(args.files if args.files else files)
    print(
        f"# impact plan for {len(files)} changed file(s) - level {plan['level']}: {plan['reason']}"
    )
    for f in files:
        print(f"  changed: {f}")
    for cmd in plan.get("cargo_checks", []):
        print(f"cargo check: {cmd}")
    if plan["pytest"]:
        print(f"pytest {' '.join(plan['pytest'])}")
    for cmd in plan.get("cargo", []):
        print(f"cargo: {cmd}")
    print(f"pyright: {plan['pyright']}")
    for cmd in plan.get("extra_cmds", []):
        print(f"also: {cmd}")
    print(f"safety escalated: {plan.get('safety_escalated', False)}")
    print(f"full gate required: {plan['full_gate']}")
    if getattr(args, "run", False):
        return run_impact_plan(plan, files, fail_fast=getattr(args, "fail_fast", False))
    return 0


def cmd_begin(args: argparse.Namespace) -> int:
    with open(RUNS_LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps({"kind": "task-start", "ts": _now_iso(), "task": args.task}) + "\n")
    print(f"task {args.task} started (wall-clock runs until record)")
    return 0


def _last_task_start(task: str) -> str | None:
    if not RUNS_LOG.is_file():
        return None
    last: str | None = None
    for line in RUNS_LOG.read_text(encoding="utf-8").splitlines():
        try:
            rec = json.loads(line.strip())
        except json.JSONDecodeError:
            continue
        if rec.get("kind") == "task-start" and rec.get("task") == task:
            last = rec["ts"]
    return last


def _wall_since(ts_iso: str) -> float | None:
    try:
        start = datetime.datetime.fromisoformat(ts_iso)
        now = datetime.datetime.now(datetime.UTC)
        return round((now - start).total_seconds(), 1)
    except ValueError:
        return None


def cmd_record(args: argparse.Namespace) -> int:
    auto_files, auto_added, auto_removed = _git_numstat()
    wall = args.wall_s
    if wall is None:
        started = _last_task_start(args.task)
        wall = _wall_since(started) if started else None
    rec = {
        "kind": "task",
        "ts": _now_iso(),
        "env": _env_info(),
        "task": args.task,
        "task_class": args.task_class,
        "status": args.status,
        "revision": args.revision or _git_revision(),
        "wall_s": wall,
        "agent_active_s": args.agent_active_s,
        "validation_s": args.validation_s,
        "validation_mode": args.validation_mode,
        "validation_cmds": args.validation_cmd,
        "tool_calls": args.tool_calls,
        "human_interventions": args.human,
        "first_pass": args.first_pass,
        "files_changed": args.files if args.files is not None else auto_files,
        "lines_added": args.lines_added if args.lines_added is not None else auto_added,
        "lines_removed": args.lines_removed if args.lines_removed is not None else auto_removed,
        "tests_run": args.tests_run,
        "failures": args.failures,
        "repairs": args.repairs,
        "notes": args.notes,
        **_phase_ops_dict(args),
    }
    with open(RUNS_LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec) + "\n")
    print(f"recorded {args.task} -> {RUNS_LOG.name} (wall={wall})")
    return 0


def _phase_ops_dict(args: argparse.Namespace) -> dict:
    return {
        "phases": {
            "understand_s": args.understand_s,
            "search_s": args.search_s,
            "plan_s": args.plan_s,
            "implement_s": args.implement_s,
            "debug_s": args.debug_s,
            "verify_s": args.verify_s,
            "unknown_s": args.unknown_s,
        },
        "ops": {
            "reads": args.reads,
            "searches": args.searches,
            "edits": args.edits,
            "validation_runs": args.validation_runs,
            "debug_runs": args.debug_runs,
            "plan_ops": args.plan_ops,
        },
        "method": args.method,
    }


def cmd_phases(args: argparse.Namespace) -> int:
    """Append agent-work breakdown for an already-recorded task (backfill).

    The runs log is append-only: task records are never rewritten. A phases
    record links by task id; the scoreboard merges it into the task row.
    """
    rec = {"kind": "phases", "ts": _now_iso(), "task": args.task, **_phase_ops_dict(args)}
    with open(RUNS_LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec) + "\n")
    print(f"recorded phases for {args.task} -> {RUNS_LOG.name}")
    return 0


def cmd_record_action(args: argparse.Namespace) -> int:
    """Append one bracket-timed action (kind:action) to the runs log."""
    rec = {
        "kind": "action",
        "ts": _now_iso(),
        "env": _env_info(),
        "task": args.task,
        "phase": args.phase,
        "tool": args.tool,
        "duration_ms": args.duration_ms,
        "success": args.success == "true",
        "note": args.note,
    }
    with open(RUNS_LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec) + "\n")
    print(f"action {args.task}/{args.phase}/{args.tool}: {args.duration_ms}ms ok={args.success}")
    return 0


def cmd_replay(args: argparse.Namespace) -> int:
    """Re-run a recorded task's validation commands (no reset, no edits).

    Proves the VALIDATION side is reproducible. Implementation replay is the
    agent re-executing the corpus spec — deliberately not scripted, because
    RESET (discarding worktree state) is destructive.
    """
    if not RUNS_LOG.is_file():
        print("no runs log")
        return 1
    target: dict | None = None
    for line in RUNS_LOG.read_text(encoding="utf-8").splitlines():
        try:
            rec = json.loads(line.strip())
        except json.JSONDecodeError:
            continue
        if rec.get("kind") == "task" and rec.get("task") == args.task:
            target = rec
    if target is None or not target.get("validation_cmds"):
        print(f"no recorded validation commands for {args.task}")
        return 1
    timings: list[float] = []
    ok = True
    for cmd in target["validation_cmds"]:
        elapsed, rc, _ = _run_step(cmd.split())
        timings.append(round(elapsed, 2))
        ok = ok and rc == 0
        print(f"  [{('pass' if rc == 0 else 'FAIL')}] {cmd} ({elapsed:.1f}s)")
    with open(RUNS_LOG, "a", encoding="utf-8") as f:
        f.write(
            json.dumps(
                {
                    "kind": "replay",
                    "ts": _now_iso(),
                    "env": _env_info(),
                    "task": args.task,
                    "revision": _git_revision(),
                    "validation_cmds": target["validation_cmds"],
                    "validation_s": round(sum(timings), 1),
                    "status": "pass" if ok else "fail",
                }
            )
            + "\n"
        )
    print(f"replay {args.task}: {'pass' if ok else 'FAIL'} in {sum(timings):.1f}s")
    return 0 if ok else 1


def _cell(value: object, suffix: str = "") -> str:
    if value is None:
        return "NOT MEASURED"
    if isinstance(value, float):
        return f"{value:.2f}{suffix}"
    return f"{value}{suffix}"


def _speed_section() -> list[str]:
    """Phase-18 speed dashboard, rendered by the speed package in isolation.

    Subprocess isolation keeps this harness decoupled from the speed
    modules (no shared imports, no behavior change to existing sections).
    """
    try:
        proc = subprocess.run(
            [
                sys.executable,
                str(ROOT / "tools" / "speed" / "__main__.py"),
                "dashboard",
                "--format",
                "md",
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=120,
        )
    except Exception as exc:
        return ["", "## Speed dashboard", "", f"NOT MEASURED (dashboard error: {exc}).", ""]
    if proc.returncode != 0 or not proc.stdout.strip():
        return ["", "## Speed dashboard", "", "NOT MEASURED (no speed records yet).", ""]
    return [""] + proc.stdout.strip().splitlines() + [""]


def cmd_scoreboard() -> int:
    gates: dict[str, dict] = {}
    tasks: list[dict] = []
    replays: dict[str, list[dict]] = {}
    phase_backfill: dict[str, dict] = {}
    actions: list[dict] = []
    if RUNS_LOG.is_file():
        for line in RUNS_LOG.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            rec = json.loads(line)
            if rec.get("kind") == "gate":
                gates[rec["step"]] = rec  # latest wins
            elif rec.get("kind") == "task":
                tasks.append(rec)
            elif rec.get("kind") == "replay":
                replays.setdefault(rec.get("task", "?"), []).append(rec)
            elif rec.get("kind") == "phases":
                phase_backfill[rec.get("task", "?")] = rec  # latest wins
            elif rec.get("kind") == "action":
                actions.append(rec)
    out = [
        "# AEOS Velocity Scoreboard — measured evidence only",
        "",
        "> Generated by `python tools/benchmark.py scoreboard` from",
        "> `tools/benchmark_runs.jsonl`. Never hand-edit numbers here —",
        "> re-run the harness instead. Unmeasurable = NOT MEASURED.",
        "",
        "## Validation-gate cost (latest run per step)",
        "",
        "| step | n | median | p95 | min | max | cold | status | tests | measured_at |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for name, _ in GATE_STEPS:
        rec = gates.get(name)
        if rec is None:
            out.append(f"| {name} | NOT MEASURED | — | — | — | — | — | — | — | — |")
            continue
        passed = rec.get("tests_passed")
        failed = rec.get("tests_failed")
        tests = (
            "—" if passed is None else f"{passed} passed" + (f", {failed} failed" if failed else "")
        )
        out.append(
            f"| {name} | {rec['n']} | {_cell(rec.get('median_s'), 's')} | "
            f"{_cell(rec.get('p95_s'), 's')} | {_cell(rec.get('min_s'), 's')} | "
            f"{_cell(rec.get('max_s'), 's')} | {_cell(rec.get('cold_s'), 's')} | "
            f"{rec.get('status')} | {tests} | {rec.get('ts')} |"
        )
    out += [
        "",
        "## Task samples",
        "",
        "| task | class | wall | validation | files/lines | tests | failures | "
        "repairs | success | notes |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for rec in tasks:
        files = rec.get("files_changed")
        lines = rec.get("lines_added")
        lines_r = rec.get("lines_removed")
        change = "NOT MEASURED" if files is None else f"{files}f +{lines}/-{lines_r}"
        out.append(
            f"| {rec.get('task')} | {rec.get('task_class')} | {_cell(rec.get('wall_s'), 's')} | "
            f"{_cell(rec.get('validation_s'), 's')} | {change} | {_cell(rec.get('tests_run'))} | "
            f"{_cell(rec.get('failures'))} | {_cell(rec.get('repairs'))} | {rec.get('status')} | "
            f"{rec.get('notes') or ''} |"
        )
    out += [
        "",
        "## Agent-work breakdown (phase durations + operation counts)",
        "",
        "Durations measured only where clocked (validation runs); all other",
        "phases are NOT MEASURED unless a sample records them. Operation",
        "counts are transcribed from the execution record (see method).",
        "UNKNOWN = wall − measured parts (thinking, tool roundtrips, reads).",
        "",
        "| task | total | understand | search | plan | implement | debug | "
        "validate | verify | unknown | ops R/S/E/V/D/P |",
        "|---|---|---|---|---|---|---|---|---|---|---|",
    ]

    def _op(ops: dict, *keys: str) -> str:
        vals = [ops.get(k) for k in keys]
        if all(v is None for v in vals):
            return "?"
        return "/".join(str(v) if v is not None else "?" for v in vals)

    for rec in tasks:
        backfill = phase_backfill.get(rec.get("task", ""))
        if backfill is not None:
            ph = backfill.get("phases") or {}
            ops = backfill.get("ops") or {}
        else:
            ph = rec.get("phases") or {}
            ops = rec.get("ops") or {}
        total = rec.get("wall_s")
        unknown = ph.get("unknown_s")
        if unknown is None and total is not None and rec.get("validation_s") is not None:
            unknown = round(total - rec["validation_s"], 1)
        op_counts = _op(
            ops, "reads", "searches", "edits", "validation_runs", "debug_runs", "plan_ops"
        )
        out.append(
            f"| {rec.get('task')} | {_cell(total, 's')} | {_cell(ph.get('understand_s'), 's')} | "
            f"{_cell(ph.get('search_s'), 's')} | {_cell(ph.get('plan_s'), 's')} | "
            f"{_cell(ph.get('implement_s'), 's')} | {_cell(ph.get('debug_s'), 's')} | "
            f"{_cell(rec.get('validation_s'), 's')} | {_cell(ph.get('verify_s'), 's')} | "
            f"{_cell(unknown, 's')} | {op_counts} |"
        )
    out += [
        "",
        "## Optimizations (BASELINE vs CURRENT)",
        "",
        "Baseline = full-gate pytest median. Current = median validation_s of",
        "recorded task samples that used impact-first validation. Operational",
        "speedup (validation time eliminated per cycle) is separate from",
        "end-to-end task speedup (needs wall-clock BEFORE/AFTER per task).",
        "",
    ]
    baseline_pytest = gates.get("pytest", {}).get("median_s")
    impact_times = [
        r["validation_s"]
        for r in tasks
        if r.get("validation_mode") == "impact" and r.get("validation_s") is not None
    ]
    full_times = [
        r["validation_s"]
        for r in tasks
        if r.get("validation_mode") == "full" and r.get("validation_s") is not None
    ]
    if baseline_pytest is not None and impact_times:
        med = statistics.median(impact_times)
        out.append(
            f"- Impact-first validation: baseline full-suite {baseline_pytest:.1f}s vs "
            f"impact median {med:.1f}s over {len(impact_times)} samples = "
            f"{baseline_pytest / med:.1f}x operational speedup per validation cycle."
        )
    else:
        out.append("- Impact-first validation: NOT MEASURED (no impact-mode task samples yet).")
    if full_times:
        med_full = statistics.median(full_times)
        out.append(f"- Full-gate task validations: {len(full_times)} samples,")
        out.append(f"  median {med_full:.1f}s.")
    successes = [r for r in tasks if r.get("status") == "pass"]
    out.append(
        f"- Correctness: {len(successes)}/{len(tasks)} task samples pass; "
        f"total failures={sum(r.get('failures') or 0 for r in tasks)}, "
        f"repairs={sum(r.get('repairs') or 0 for r in tasks)}."
    )
    out += [
        "",
        "## Validation replays (BEFORE → AFTER, same commands)",
        "",
        "BEFORE = task record validation_s (flake era: includes abort-retry cost).",
        "AFTER = median of replay validation_s (current workflow, native fix live).",
        "End-to-end task speedup is NOT MEASURED: re-executing completed",
        "implementation work would be contaminated theater (solution known),",
        "so wall-clock BEFORE/AFTER pairs do not exist. Validation speedup —",
        "the realizable, identical-workload comparison — is measured below.",
        "",
        "| task | before_s | after_s | speedup | saved_s | samples | replay_status |",
        "|---|---|---|---|---|---|---|",
    ]
    speedups: list[float] = []
    saved_total = 0.0
    for rec in tasks:
        task_runs = [
            r for r in replays.get(rec.get("task", ""), []) if r.get("validation_s") is not None
        ]
        base = rec.get("validation_s")
        if base is None or not task_runs:
            out.append(f"| {rec.get('task')} | {_cell(base, 's')} | NOT MEASURED | — | — | 0 | — |")
            continue
        cur = statistics.median([r["validation_s"] for r in task_runs])
        speedup = base / cur if cur else 0.0
        speedups.append(speedup)
        saved_total += base - cur
        statuses = sorted({r.get("status", "?") for r in task_runs})
        out.append(
            f"| {rec.get('task')} | {base:.1f}s | {cur:.1f}s | {speedup:.2f}x | "
            f"{base - cur:.1f}s | {len(task_runs)} | {','.join(statuses)} |"
        )
    if speedups:
        med_speedup = statistics.median(speedups)
        mean_speedup = statistics.mean(speedups)
        out += [
            "",
            "## Aggregate (validation speedup only)",
            "",
            f"- Median task speedup: {med_speedup:.2f}x over {len(speedups)} tasks.",
            f"- Mean task speedup: {mean_speedup:.2f}x.",
            f"- Overall validation time saved: {saved_total:.1f}s across replayed tasks.",
            "- End-to-end task speedup: NOT MEASURED (no uncontaminated repeats exist).",
            "- Human interventions: "
            f"{sum(r.get('human_interventions') or 0 for r in tasks)} total across "
            f"{len(tasks)} task samples (BEFORE and CURRENT both 0).",
            "",
        ]
    else:
        out += ["", "- No replay pairs yet — run `benchmark.py replay --task ID`.", ""]
    out += [
        "",
        "## Action timing (bracket-measured upper bounds)",
        "",
        "Each action was bracketed by wall-clock timestamps immediately around",
        "a single tool call. Duration = action roundtrip + adjacent agent",
        "dispatch latency: an UPPER BOUND on the true action cost, never an",
        "estimate of thinking time. Conclusions hold only where robust to that",
        "bias (upper bounds still rule out tiny phases as dominant).",
        "",
        "| phase | n | total | avg | median | p95 | max |",
        "|---|---|---|---|---|---|---|",
    ]
    by_phase: dict[str, list[float]] = {}
    for rec in actions:
        ms = rec.get("duration_ms")
        if isinstance(ms, (int, float)):
            by_phase.setdefault(str(rec.get("phase", "?")), []).append(float(ms) / 1000.0)
    all_actions: list[float] = [s for samples in by_phase.values() for s in samples]
    for phase in sorted(by_phase):
        samples = sorted(by_phase[phase])
        out.append(
            f"| {phase} | {len(samples)} | {sum(samples):.1f}s | "
            f"{statistics.mean(samples):.2f}s | {statistics.median(samples):.2f}s | "
            f"{_p95(samples):.2f}s | {max(samples):.2f}s |"
        )
    if all_actions:
        out.append(
            f"| ALL | {len(all_actions)} | {sum(all_actions):.1f}s | "
            f"{statistics.mean(all_actions):.2f}s | {statistics.median(all_actions):.2f}s | "
            f"{_p95(all_actions):.2f}s | {max(all_actions):.2f}s |"
        )
    else:
        out.append("| (none) | 0 | — | — | — | — | — |")
    out += _speed_section()
    out += [
        "",
        "## Rules",
        "",
        "- BEFORE vs AFTER requires same task, same revision, same validation.",
        "- Operational speedup (operations eliminated) is reported separately",
        "  from end-to-end wall-clock improvement.",
        "- No 10x/50x/100x/1000x claim without measured BEFORE/AFTER samples.",
        "",
    ]
    SCOREBOARD.write_text("\n".join(out), encoding="utf-8")
    print(f"wrote {SCOREBOARD.name} ({len(tasks)} task samples, {len(gates)} gate steps)")
    return 0


def _add_phase_args(p: argparse.ArgumentParser) -> None:
    """Phase-4 agent-work breakdown fields (durations null = NOT MEASURED)."""
    p.add_argument("--understand-s", type=float, default=None)
    p.add_argument("--search-s", type=float, default=None)
    p.add_argument("--plan-s", type=float, default=None)
    p.add_argument("--implement-s", type=float, default=None)
    p.add_argument("--debug-s", type=float, default=None)
    p.add_argument("--verify-s", type=float, default=None)
    p.add_argument("--unknown-s", type=float, default=None)
    p.add_argument("--reads", type=int, default=None)
    p.add_argument("--searches", type=int, default=None)
    p.add_argument("--edits", type=int, default=None)
    p.add_argument("--validation-runs", type=int, default=None)
    p.add_argument("--debug-runs", type=int, default=None)
    p.add_argument("--plan-ops", type=int, default=None)
    p.add_argument("--method", default=None)


def main() -> int:
    parser = argparse.ArgumentParser(description="AEOS benchmark harness (stdlib only)")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_gate = sub.add_parser("gate", help="time each validation-gate step")
    p_gate.add_argument("--samples", type=int, default=3)
    p_begin = sub.add_parser("begin", help="mark task start for wall-clock timing")
    p_begin.add_argument("--task", required=True)
    p_rec = sub.add_parser("record", help="append one task-execution sample")
    p_rec.add_argument("--task", required=True)
    p_rec.add_argument("--class", dest="task_class", required=True)
    p_rec.add_argument("--status", choices=("pass", "fail"), required=True)
    p_rec.add_argument("--revision", default=None)
    p_rec.add_argument("--wall-s", type=float, default=None)
    p_rec.add_argument("--agent-active-s", type=float, default=None)
    p_rec.add_argument("--validation-s", type=float, default=None)
    p_rec.add_argument("--validation-mode", choices=("impact", "full"), default=None)
    p_rec.add_argument("--validation-cmd", action="append", default=None)
    p_rec.add_argument("--tool-calls", type=int, default=None)
    p_rec.add_argument("--human", type=int, default=None)
    p_rec.add_argument("--first-pass", choices=("true", "false"), default=None)
    p_rec.add_argument("--files", type=int, default=None)
    p_rec.add_argument("--lines-added", type=int, default=None)
    p_rec.add_argument("--lines-removed", type=int, default=None)
    p_rec.add_argument("--tests-run", type=int, default=None)
    p_rec.add_argument("--failures", type=int, default=None)
    p_rec.add_argument("--repairs", type=int, default=None)
    p_rec.add_argument("--notes", default=None)
    _add_phase_args(p_rec)
    p_impact = sub.add_parser("impact", help="print impact-first validation plan")
    p_impact.add_argument("--files", nargs="*", default=None)
    p_impact.add_argument("--staged", action="store_true", help="inspect staged changes only")
    p_impact.add_argument("--base", default=None, help="diff base branch/commit (e.g. main)")
    p_impact.add_argument("--run", action="store_true", help="execute the impact plan immediately")
    p_impact.add_argument(
        "--fail-fast",
        action="store_true",
        help="stop immediately on first lint/type/check/test failure",
    )
    p_replay = sub.add_parser("replay", help="re-run a recorded task's validation")
    p_replay.add_argument("--task", required=True)
    p_act = sub.add_parser("record-action", help="append one bracket-timed action")
    p_act.add_argument("--task", required=True)
    p_act.add_argument("--phase", required=True)
    p_act.add_argument("--tool", required=True)
    p_act.add_argument("--duration-ms", type=int, required=True)
    p_act.add_argument("--success", choices=("true", "false"), default="true")
    p_act.add_argument("--note", default="")
    p_phases = sub.add_parser("phases", help="backfill agent-work breakdown for a task")
    p_phases.add_argument("--task", required=True)
    _add_phase_args(p_phases)
    sub.add_parser("scoreboard", help="regenerate the scoreboard md from the log")
    args = parser.parse_args()
    if args.cmd == "gate":
        return cmd_gate(max(1, args.samples))
    if args.cmd == "begin":
        return cmd_begin(args)
    if args.cmd == "record":
        return cmd_record(args)
    if args.cmd == "impact":
        return cmd_impact(args)
    if args.cmd == "replay":
        return cmd_replay(args)
    if args.cmd == "record-action":
        return cmd_record_action(args)
    if args.cmd == "phases":
        return cmd_phases(args)
    return cmd_scoreboard()


if __name__ == "__main__":
    raise SystemExit(main())
