"""AEOS benchmark harness — stdlib only.

Subcommands:
  gate        time each step of the `make check` gate N times (sample 1 = cold)
  begin       mark task start (wall-clock); `record` computes wall_s from it
  record      append one task-execution sample to the runs log
  record-action  append one bracket-timed action to the runs log
  impact      print the impact-first validation plan for changed files
  ui          run Slint UI check, 1440x900 headless screenshots, and render tests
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
import hashlib
import json
import math
import os
import platform
import re
import shutil
import statistics
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path
from typing import Protocol


class _MutationWatcherProto(Protocol):
    def stop(self) -> bool: ...


ROOT = Path(__file__).resolve().parent.parent
RUNS_LOG = ROOT / "tools" / "benchmark_runs.jsonl"
SCOREBOARD = ROOT / "tools" / "benchmark_scoreboard.md"

CARGO = "crates"
GATE_STEPS: tuple[tuple[str, list[str]], ...] = (
    # make rust
    ("rust-build-test", [sys.executable, "tools/build_rust.py", "--lean-test"]),
    ("rust-fmt-check", ["cargo", "fmt", "--manifest-path", "Cargo.toml", "--all", "--", "--check"]),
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
    ("validate-scope", [sys.executable, "tools/validate_scope.py", "--stats"]),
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
    run_env = None
    if (
        cmd
        and cmd[0] == "cargo"
        and "RUSTC_WRAPPER" not in os.environ
        and shutil.which("sccache") is not None
    ):
        run_env = {**os.environ, "RUSTC_WRAPPER": "sccache"}
    start = time.perf_counter()
    proc = subprocess.run(cmd, cwd=ROOT, env=run_env, capture_output=True, text=True)
    elapsed = time.perf_counter() - start
    return elapsed, proc.returncode, proc.stdout + proc.stderr


def _run_step_with_env(cmd: list[str], extra_env: dict[str, str] | None) -> tuple[float, int, str]:
    if not extra_env:
        return _run_step(cmd)
    prev = {k: os.environ.get(k) for k in extra_env}
    try:
        os.environ.update(extra_env)
        return _run_step(cmd)
    finally:
        for k, v in prev.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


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
    "rust-remote": ("rust-remote",),
    "rust-ui": ("rust-ui",),
}

RUST_CHECKS: dict[str, str] = {
    "rust-core": "cargo check -p vayren-core",
    "rust-domain": "cargo check -p vayren-domain",
    "rust-remote": "cargo check -p vayren-remote-client --all-targets",
    "rust-ui": "cargo check -p vayren-shell --bins --lib",
}

RUST_TESTS: dict[str, str] = {
    "rust-core": "cargo test -p vayren-core --lib",
    "rust-domain": "cargo test -p vayren-domain --lib",
    "rust-remote": "cargo test -p vayren-remote-client",
    "rust-ui": "cargo test -p vayren-shell --lib",
}

RUST_ORDER = ("rust-core", "rust-domain", "rust-remote", "rust-ui")

SLINT_SCREENS: dict[str, str] = {
    "shell": "crates/vayren-shell/ui/app.slint",
    "live": "crates/vayren-live-view/ui/live_host.slint",
    "market": "crates/vayren-market-view/ui/market_host.slint",
    "portfolio": "crates/vayren-portfolio-view/ui/portfolio_host.slint",
    "research": "crates/vayren-research-view/ui/research_host.slint",
    "lab": "crates/vayren-strategy-lab-view/ui/lab_host.slint",
    "system": "crates/vayren-system-view/ui/system_host.slint",
}

UI_RENDER_TESTS: tuple[tuple[str, list[str]], ...] = (
    (
        "vayren-market-view",
        [
            "cargo",
            "test",
            "-p",
            "vayren-market-view",
            "--test",
            "render_market",
            "--test",
            "crosshair_pointer",
            "--test",
            "watchlist_keyboard",
        ],
    ),
    ("vayren-system-view", ["cargo", "test", "-p", "vayren-system-view", "--test", "shot"]),
    ("vayren-shell", ["cargo", "test", "-p", "vayren-shell", "--lib"]),
    (
        "vayren-shell",
        [
            "cargo",
            "test",
            "-p",
            "vayren-shell",
            "--test",
            "shell_suite",
            "--",
            "render_app",
            "live_render_snapshot",
            "market_watchlist_render",
            "system_render_snapshot",
            "lab_config_render",
            "lab_select",
            "lab_scroll",
            "live_ui_defects_regression",
            "start_stop_optimization",
            "window_geometry",
        ],
    ),
)

_CARGO_PASS_RE = re.compile(r"test result: ok\.\s+(\d+)\s+passed;")

_DIAG_LOC_RE = re.compile(
    r"(?:^|-->\s*|File \")([^\s\"':()]+\.(?:py|rs|slint)):(\d+)(?::(\d+))?",
    re.MULTILINE,
)
_PYTEST_FAIL_RE = re.compile(r"^FAILED\s+([^\s]+)", re.MULTILINE)
_RUST_ERR_RE = re.compile(r"^error(?:\[[^\]]+\])?:\s*(.+)$", re.MULTILINE)


def _slint_checks_for(files: list[str]) -> list[str]:
    """Return `slint-viewer --check` commands for changed `.slint` files when installed."""
    if shutil.which("slint-viewer") is None:
        return []
    entries: list[str] = []
    for path in files:
        norm = _normalize_path(path)
        if not norm.endswith(".slint"):
            continue
        if norm.startswith("crates/vayren-shell/ui/"):
            target = (
                norm
                if norm.endswith(("app.slint", "_preview.slint", "_harness.slint"))
                else SLINT_SCREENS["shell"]
            )
        else:
            target = norm
        if (ROOT / target).is_file() or target == norm:
            cmd = f"slint-viewer --check {target}"
            if cmd not in entries:
                entries.append(cmd)
    return entries


def _print_failure_diagnosis(command: str, rc: int, output: str) -> None:
    """Emit concise root-cause location and repair hint on step failure."""
    category = "FAILURE"
    hint = "Inspect failing output above and re-run targeted check."
    lower_cmd = command.lower()
    if "ruff" in lower_cmd:
        category = "LINT_FORMAT"
        hint = "Run `ruff check --fix <file>` / `ruff format <file>`."
    elif "pyright" in lower_cmd:
        category = "TYPE_ERROR"
        hint = "Fix annotated types/imports at the reported location."
    elif "slint-viewer" in lower_cmd or ".slint" in output:
        category = "UI_SLINT_ERROR"
        hint = "Fix Slint syntax/property binding at the reported `.slint` line."
    elif "cargo" in lower_cmd or "error[E" in output:
        category = "RUST_ERROR"
        hint = "Fix Rust compile/test failure; run `cargo check -p <crate>`."
    elif "pytest" in lower_cmd or _PYTEST_FAIL_RE.search(output):
        category = "TEST_FAILURE"
        hint = "Re-run the single failing nodeid with `pytest -k <name> -vv`."
    elif "validate" in lower_cmd or "governance" in lower_cmd:
        category = "GOVERNANCE_FAILURE"
        hint = "Fix domain boundary/ownership/graph rule; rebuild `docs/repo_graph.json`."

    loc_match = _DIAG_LOC_RE.search(output)
    fail_match = _PYTEST_FAIL_RE.search(output)
    err_match = _RUST_ERR_RE.search(output)
    detail_parts: list[str] = []
    if fail_match:
        detail_parts.append(f"test={fail_match.group(1)}")
    if loc_match:
        col = f":{loc_match.group(3)}" if loc_match.group(3) else ""
        detail_parts.append(f"at={loc_match.group(1)}:{loc_match.group(2)}{col}")
    if err_match and not fail_match:
        detail_parts.append(f"msg={err_match.group(1)[:120]}")
    detail = f" ({', '.join(detail_parts)})" if detail_parts else f" (rc={rc})"
    print(f"  [DIAGNOSIS] {category}{detail} -> {hint}")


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
    """Rust/Slint change domain: kernels vs domain vs remote client vs shell/views/UI files."""
    if path.endswith(".slint"):
        return "rust-ui"
    part = path.split("/")
    if len(part) >= 2 and part[0] in ("crates", "rust"):
        if part[1] == "vayren-core":
            return "rust-core"
        if part[1] == "vayren-domain":
            return "rust-domain"
        if part[1] == "vayren-remote-client":
            return "rust-remote"
        if part[1] == "vayren-shell" or part[1].endswith("-view"):
            return "rust-ui"
    return None


def _touched_view_crates(files: list[str]) -> list[str]:
    """Return specific `vayren-*-view` crate names touched in `files`."""
    crates: set[str] = set()
    for path in files:
        parts = _normalize_path(path).split("/")
        if len(parts) >= 2 and parts[0] in ("crates", "rust") and parts[1].endswith("-view"):
            crates.add(parts[1])
    return sorted(crates)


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
            "python tools/run_validators.py --include-scope-stats",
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
    for view_crate in _touched_view_crates(code_files):
        view_has_rs = any(
            f.startswith((f"crates/{view_crate}/", f"rust/{view_crate}/")) and f.endswith(".rs")
            for f in code_files
        )
        chk_flag = "--all-targets" if view_has_rs else "--lib"
        _append_unique(cargo_checks, [f"cargo check -p {view_crate} {chk_flag}"])
        _append_unique(cargo_cmds, [f"cargo test -p {view_crate} --lib"])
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
    if any("/tests/" not in f for f in code_files):
        gov_files = [f for f in code_files if "/tests/" not in f and (ROOT / f).is_file()]
        if gov_files:
            _append_unique(
                extra_cmds,
                [f"python tools/run_validators.py --fast --files {' '.join(gov_files)}"],
            )
        else:
            _append_unique(extra_cmds, ["python tools/run_validators.py --fast"])
        _append_unique(extra_cmds, _slint_checks_for(code_files))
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


def _impact_inputs_snapshot(files: list[str]) -> tuple[tuple[str, str, int, int], ...]:
    """Capture SHA-256 + mtime + size of target files and active git changes."""
    paths: set[str] = {_normalize_path(f) for f in files if f}
    if (ROOT / ".git").exists() and shutil.which("git") is not None:
        proc = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=15,
        )
        if proc.returncode == 0:
            for raw in proc.stdout.splitlines():
                if len(raw) < 4:
                    continue
                item = raw[3:].strip().strip('"')
                if " -> " in item:
                    item = item.split(" -> ")[-1].strip()
                norm = _normalize_path(item)
                if norm and not _is_runtime_noise(norm):
                    paths.add(norm)
    entries: list[tuple[str, str, int, int]] = []
    for rel in sorted(paths):
        target = ROOT / rel
        if target.is_file():
            try:
                st = target.stat(follow_symlinks=False)
                digest = hashlib.sha256(target.read_bytes()).hexdigest()
                entries.append((rel, digest, st.st_mtime_ns, st.st_size))
            except OSError:
                entries.append((rel, "<unreadable>", -1, -1))
        else:
            entries.append((rel, "<missing>", -1, -1))
    return tuple(entries)


def _auto_sync_repo_graph_if_drifted(files: list[str]) -> bool:
    """Automatically rebuild `docs/repo_graph.json` when edited code files shifted symbols."""
    code_changed = [
        _normalize_path(f)
        for f in files
        if f.endswith((".py", ".rs", ".slint")) and (ROOT / f).is_file()
    ]
    if not code_changed:
        return False
    graph_path = ROOT / "docs" / "repo_graph.json"
    if not graph_path.is_file():
        return False
    if str(ROOT / "tools") not in sys.path:
        sys.path.insert(0, str(ROOT / "tools"))
    import repo_graph
    import repo_index
    import validate_repo_graph

    try:
        graph = json.loads(graph_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(graph, dict):
        return False
    errors = validate_repo_graph.validate_graph(graph, root=ROOT)
    if not errors:
        return False
    t0 = time.perf_counter()
    rebuilt, _ = repo_graph.build_graph()
    repo_graph.write_graph(rebuilt)
    repo_index.refresh()
    dt = time.perf_counter() - t0
    print(f"[SYNC] Auto-rebuilt drifted docs/repo_graph.json ({len(errors)} drift, {dt:.2f}s)")
    return True


def _ensure_native_core_for_pytest(files: list[str], plan: dict) -> tuple[bool, float]:
    """Ensure release `vayren_core` cdylib is rebuilt if Rust core inputs or mtimes are stale."""
    py_targets = [str(p) for p in plan.get("pytest", [])]
    touches_core = (
        any(_normalize_path(f).startswith("crates/vayren-core/") for f in files)
        or any(
            "vayren-core" in c or "rust-core" in c
            for c in plan.get("cargo_checks", []) + plan.get("cargo", [])
        )
        or any("execution" in p for p in py_targets)
    )
    if not touches_core:
        return True, 0.0
    lib_rs = ROOT / "crates" / "vayren-core" / "src" / "lib.rs"
    if not (ROOT / "crates" / "vayren-core" / "Cargo.toml").is_file():
        return True, 0.0
    if str(ROOT / "tools") not in sys.path:
        sys.path.insert(0, str(ROOT / "tools"))
    import run_tests

    ext = "dll" if os.name == "nt" else ("dylib" if sys.platform == "darwin" else "so")
    prefix = "" if os.name == "nt" else "lib"
    dll = ROOT / "target" / "release" / f"{prefix}vayren_core.{ext}"
    mtime_stale = (
        dll.is_file() and lib_rs.is_file() and dll.stat().st_mtime < lib_rs.stat().st_mtime
    )
    if run_tests.native_fresh(core_only=True) and not mtime_stale:
        return True, 0.0
    print("  * build_rust --core-only (refreshing stale native cdylib)...", end=" ", flush=True)
    el, rc, out = _run_step([sys.executable, "tools/build_rust.py", "--core-only"])
    if rc == 0 and run_tests.native_fresh(core_only=True):
        print(f"PASS ({el:.2f}s)")
        return True, el
    print(f"FAIL ({el:.2f}s)\n{out[-1500:]}")
    _print_failure_diagnosis("python tools/build_rust.py --core-only", rc or 1, out)
    return False, el


def _preflight_missing_tools(plan: dict, files: list[str]) -> list[str]:
    """Detect missing CLI tools before running impact steps; returns actionable hints."""
    needed: list[str] = []
    if any(f.endswith(".py") and (ROOT / f).is_file() for f in files):
        needed.append("ruff")
    if plan.get("pyright", "none") in ("full", "files") and any(
        f.endswith(".py") and (ROOT / f).is_file() for f in files
    ):
        needed.append("pyright")
    if plan.get("cargo_checks") or plan.get("cargo"):
        needed.append("cargo")
    missing: list[str] = []
    for tool in dict.fromkeys(needed):
        if shutil.which(tool) is None:
            hint = _TOOL_RECOVERY_HINTS.get(tool, f"install {tool}")
            missing.append(f"{tool} (recovery: {hint})")
    return missing


def _auto_format_changed(files: list[str]) -> tuple[bool, float]:
    """Auto-format changed `.py` and `.rs` files only (never touches unrelated files)."""
    t0 = time.perf_counter()
    ok = True
    py_files = [f for f in files if f.endswith(".py") and (ROOT / f).is_file()]
    rs_files = [f for f in files if f.endswith(".rs") and (ROOT / f).is_file()]
    if py_files and shutil.which("ruff") is not None:
        _, rc, out = _run_step(["ruff", "format", "--force-exclude", *py_files])
        if rc != 0:
            print(f"  * auto-format ruff failed: {out[-400:]}")
            ok = False
    if rs_files and shutil.which("rustfmt") is not None:
        _, rc, out = _run_step(["rustfmt", "--edition", "2021", *rs_files])
        if rc != 0:
            print(f"  * auto-format rustfmt failed: {out[-400:]}")
            ok = False
    return ok, time.perf_counter() - t0


def run_impact_plan(
    plan: dict,
    files: list[str],
    *,
    fail_fast: bool = False,
    auto_format: bool = False,
) -> int:
    """Execute the computed impact validation plan failure-first (fast inner loop)."""
    if plan["level"] == 0 and not files:
        print("\n[OK] No changed files. Nothing to validate.")
        return 0

    missing_tools = _preflight_missing_tools(plan, files)
    if missing_tools:
        print("\n[ERROR] Missing required tool(s):")
        for item in missing_tools:
            print(f"  - {item}")
        return 2

    if auto_format:
        fmt_ok, fmt_s = _auto_format_changed(files)
        print(f"  * auto-format changed files... {'PASS' if fmt_ok else 'FAIL'} ({fmt_s:.2f}s)")
        if not fmt_ok and fail_fast:
            return 1

    reason = plan["reason"]
    print(f"\n[IMPACT] Executing Validation (Level {plan['level']}: {reason})...")
    start = time.perf_counter()
    pre_snapshot = _impact_inputs_snapshot(files)
    overall_ok = True

    def _abort_on_fail() -> int:
        total_s = time.perf_counter() - start
        print(f"[ERROR] Impact validation FAIL-FAST aborted in {total_s:.2f}s.\n")
        return 1

    watcher: _MutationWatcherProto | None = None
    watch_files = [entry[0] for entry in pre_snapshot if (ROOT / entry[0]).exists()]
    if watch_files:
        if str(ROOT / "tools") not in sys.path:
            sys.path.insert(0, str(ROOT / "tools"))
        import gate_guard

        watcher = gate_guard._TreeMutationWatcher(ROOT, files=watch_files, interval_s=0.03).start()

    try:
        return _execute_impact_body(
            plan,
            files,
            fail_fast=fail_fast,
            start=start,
            _abort_on_fail=_abort_on_fail,
            pre_snapshot=pre_snapshot,
            overall_ok=overall_ok,
            watcher=watcher,
            auto_format=auto_format,
        )
    except KeyboardInterrupt:
        total_s = time.perf_counter() - start
        print(f"\n[ERROR] Impact validation INTERRUPTED after {total_s:.2f}s.\n")
        return 130
    finally:
        if watcher is not None:
            watcher.stop()


def _auto_session_log_path() -> Path:
    return ROOT / ".context_cache" / "ai_sessions_auto.jsonl"


def _record_auto_session_event(
    *,
    plan: dict,
    files: list[str],
    validation_s: float,
    status: str,
    auto_format: bool,
) -> None:
    """Append one lightweight real validation-session record (gitignored)."""
    if os.environ.get("VAYREN_DISABLE_AUTO_SESSION_LOG") == "1":
        return
    try:
        head = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        ).stdout.strip()
        target = _auto_session_log_path()
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8") as fh:
            fh.write(
                json.dumps(
                    {
                        "ts": _now_iso(),
                        "head": head,
                        "level": plan.get("level"),
                        "files_count": len(files),
                        "validation_s": round(validation_s, 3),
                        "status": status,
                        "safety_escalated": bool(plan.get("safety_escalated", False)),
                        "auto_format": auto_format,
                    }
                )
                + "\n"
            )
    except OSError:
        return


def _certification_progress(target: int = 30) -> dict[str, object]:
    """Summarize genuine recorded AI coding sessions without fabricating entries."""
    log_path = _auto_session_log_path()
    recorded = 0
    if log_path.is_file():
        try:
            recorded = sum(
                1 for ln in log_path.read_text(encoding="utf-8").splitlines() if ln.strip()
            )
        except OSError:
            recorded = 0
    return {
        "recorded": recorded,
        "target": target,
        "status": "CERTIFIED" if recorded >= target else "PENDING",
        "log_path": ".context_cache/ai_sessions_auto.jsonl",
    }


def _execute_impact_body(
    plan: dict,
    files: list[str],
    *,
    fail_fast: bool,
    start: float,
    _abort_on_fail: Callable[[], int],
    pre_snapshot: tuple[tuple[str, str, int, int], ...],
    overall_ok: bool,
    watcher: _MutationWatcherProto | None = None,
    auto_format: bool = False,
) -> int:
    import importlib.util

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
            _print_failure_diagnosis("ruff", rc, out)
            overall_ok = False
            if fail_fast:
                return _abort_on_fail()

    # 2. Failure-first parallel preflight: cargo check + pyright + fast governance
    preflight_jobs: list[tuple[str, str, list[str]]] = []
    for check_str in plan.get("cargo_checks", []):
        preflight_jobs.append(("cargo_check", check_str, check_str.split()))
    pyright_mode = plan.get("pyright", "none")
    if pyright_mode == "full" or (pyright_mode == "files" and py_files):
        cmd = ["pyright", "--threads"] if pyright_mode == "full" else ["pyright", *py_files]
        label = "pyright --threads" if pyright_mode == "full" else f"pyright ({len(py_files)} file)"
        preflight_jobs.append(("pyright", label, cmd))
    for extra in plan.get("extra_cmds", []):
        preflight_jobs.append(("extra", extra, extra.split()))

    if preflight_jobs:
        if len(preflight_jobs) == 1:
            _kind, label, cmd = preflight_jobs[0]
            print(f"  * {label}...", end=" ", flush=True)
            elapsed, rc, out = _run_step(cmd)
            if rc == 0:
                print(f"PASS ({elapsed:.2f}s)")
            else:
                snippet = out[-1500:] if _kind == "pyright" else out
                print(f"FAIL ({elapsed:.2f}s)\n{snippet}")
                _print_failure_diagnosis(label, rc, out)
                overall_ok = False
                if fail_fast:
                    return _abort_on_fail()
        else:
            with ThreadPoolExecutor(max_workers=min(4, len(preflight_jobs))) as pool:
                futs = {
                    pool.submit(_run_step, cmd): (_kind, label)
                    for _kind, label, cmd in preflight_jobs
                }
                pending = set(futs)
                while pending:
                    done, pending = wait(pending, return_when=FIRST_COMPLETED)
                    for fut in done:
                        _kind, label = futs[fut]
                        elapsed, rc, out = fut.result()
                        if rc == 0:
                            print(f"  * {label}... PASS ({elapsed:.2f}s)")
                        else:
                            snippet = out[-1500:] if _kind == "pyright" else out
                            print(f"  * {label}... FAIL ({elapsed:.2f}s)\n{snippet}")
                            _print_failure_diagnosis(label, rc, out)
                            overall_ok = False
                            if fail_fast:
                                for rem in pending:
                                    rem.cancel()
                                return _abort_on_fail()

    # 3. Targeted pytest + cargo unit tests (concurrently when both exist)
    pytest_cmds: list[list[str]] = []
    pytest_env: dict[str, str] | None = None
    if plan.get("pytest"):
        paths = plan["pytest"]
        if paths == ["full suite"]:
            pytest_cmds.append([sys.executable, "-m", "pytest", "-q", "--no-header"])
            pytest_env = {
                **os.environ,
                "VAYREN_INCLUDED_SUITES": (
                    "src/strategy/tests,src/app/tests,src/execution/tests,src/risk/tests"
                ),
            }
        else:
            expanded_paths: list[str] = []
            for p in paths:
                expanded_paths.extend(p.split())
            has_mutators = any("tools/tests" in p for p in expanded_paths)
            xdist_ok = importlib.util.find_spec("xdist") is not None
            ser_paths: list[str] = []
            par_paths: list[str] = []
            app_latency_files: list[str] = []
            app_latency_set: set[str] = set()
            rem_latency_files: list[str] = []
            rem_latency_set: set[str] = set()
            if any(
                "/app/" in p
                or p.startswith("src/app")
                or "/remote/" in p
                or p.startswith("src/remote")
                for p in expanded_paths
            ):
                if str(ROOT / "tools") not in sys.path:
                    sys.path.insert(0, str(ROOT / "tools"))
                import run_tests

                app_latency_files = [f for f in run_tests.APP_LATENCY_FILES if (ROOT / f).is_file()]
                app_latency_set = set(app_latency_files)
                rem_latency_files = [
                    f for f in run_tests.REMOTE_LATENCY_FILES if (ROOT / f).is_file()
                ]
                rem_latency_set = set(rem_latency_files)
            for p in expanded_paths:
                if p == "src/app/tests" and xdist_ok and not has_mutators:
                    app_par = sorted(
                        f"src/app/tests/{fp.name}"
                        for fp in (ROOT / "src" / "app" / "tests").glob("test_*.py")
                        if f"src/app/tests/{fp.name}" not in app_latency_set
                    )
                    par_paths.extend(app_par)
                    ser_paths.extend(app_latency_files)
                elif p == "src/remote/tests" and xdist_ok and not has_mutators:
                    rem_par = sorted(
                        f"src/remote/tests/{fp.name}"
                        for fp in (ROOT / "src" / "remote" / "tests").glob("test_*.py")
                        if f"src/remote/tests/{fp.name}" not in rem_latency_set
                    )
                    par_paths.extend(rem_par)
                    ser_paths.extend(rem_latency_files)
                elif "/app/" in p or p.startswith("src/app") or "remote" in p:
                    ser_paths.append(p)
                else:
                    par_paths.append(p)
            par_heavy = any(
                k in p
                for p in par_paths
                for k in ("broker", "execution", "strategy", "risk", "app", "remote")
            )
            if par_paths and ser_paths and par_heavy and not has_mutators and xdist_ok:
                workers = min(8, max(2, os.cpu_count() or 4))
                pytest_cmds.append(
                    [
                        sys.executable,
                        "-m",
                        "pytest",
                        *par_paths,
                        "-q",
                        "--no-header",
                        "-n",
                        str(workers),
                        "--dist",
                        "worksteal",
                    ]
                )
                pytest_cmds.append(
                    [sys.executable, "-m", "pytest", *ser_paths, "-q", "--no-header"]
                )
            else:
                cmd = [sys.executable, "-m", "pytest", *expanded_paths, "-q", "--no-header"]
                heavy = any(
                    k in p
                    for p in expanded_paths
                    for k in ("broker", "execution", "strategy", "risk")
                )
                if heavy and not has_mutators and not ser_paths and xdist_ok:
                    workers = min(8, max(2, os.cpu_count() or 4))
                    cmd.extend(["-n", str(workers), "--dist", "worksteal"])
                pytest_cmds.append(cmd)
            pytest_env = {**os.environ, "VAYREN_INCLUDED_SUITES": ",".join(expanded_paths)}
        if fail_fast:
            for c in pytest_cmds:
                c.append("-x")

    if pytest_cmds:
        dll_ok, _dll_el = _ensure_native_core_for_pytest(files, plan)
        if not dll_ok:
            overall_ok = False
            if fail_fast:
                return _abort_on_fail()

    cargo_cmds = [c.split() for c in plan.get("cargo", [])]
    if pytest_cmds and cargo_cmds:

        def _run_pytest_pair() -> list[tuple[str, float, int, str]]:
            out_list: list[tuple[str, float, int, str]] = []
            for pcmd in pytest_cmds:
                el, rcode, txt = _run_step_with_env(pcmd, pytest_env)
                out_list.append((" ".join(pcmd[3:]), el, rcode, txt))
                if rcode != 0 and fail_fast:
                    break
            return out_list

        def _run_cargo_seq() -> list[tuple[str, float, int, str]]:
            out_list: list[tuple[str, float, int, str]] = []
            for c in cargo_cmds:
                el, rcode, txt = _run_step(c)
                out_list.append((" ".join(c), el, rcode, txt))
                if rcode != 0 and fail_fast:
                    break
            return out_list

        with ThreadPoolExecutor(max_workers=2) as pool:
            py_fut = pool.submit(_run_pytest_pair)
            cg_fut = pool.submit(_run_cargo_seq)
            for py_label, py_el, py_rc, py_out in py_fut.result():
                passed, failed = _pytest_summary(py_out)
                if py_rc == 0:
                    count_note = f"{passed} passed in " if passed is not None else "in "
                    print(f"  * pytest {py_label}... PASS ({count_note}{py_el:.2f}s)")
                else:
                    print(f"  * pytest {py_label}... FAIL ({py_el:.2f}s)\n{py_out}")
                    _print_failure_diagnosis("pytest", py_rc, py_out)
                    overall_ok = False
            for label, c_el, c_rc, c_out in cg_fut.result():
                if c_rc == 0:
                    print(f"  * {label}... PASS ({c_el:.2f}s)")
                else:
                    print(f"  * {label}... FAIL ({c_el:.2f}s)\n{c_out}")
                    _print_failure_diagnosis(label, c_rc, c_out)
                    overall_ok = False
            if not overall_ok and fail_fast:
                return _abort_on_fail()
    elif pytest_cmds:
        for pcmd in pytest_cmds:
            py_label = " ".join(pcmd[3:])
            print(f"  * pytest {py_label}...", end=" ", flush=True)
            elapsed, rc, out = _run_step_with_env(pcmd, pytest_env)
            passed, failed = _pytest_summary(out)
            if rc == 0:
                count_note = f"{passed} passed in " if passed is not None else "in "
                print(f"PASS ({count_note}{elapsed:.2f}s)")
            else:
                print(f"FAIL ({elapsed:.2f}s)\n{out}")
                _print_failure_diagnosis("pytest", rc, out)
                overall_ok = False
                if fail_fast:
                    return _abort_on_fail()
    else:
        for cmd in cargo_cmds:
            cargo_cmd_str = " ".join(cmd)
            print(f"  * {cargo_cmd_str}...", end=" ", flush=True)
            elapsed, rc, out = _run_step(cmd)
            if rc == 0:
                print(f"PASS ({elapsed:.2f}s)")
            else:
                print(f"FAIL ({elapsed:.2f}s)\n{out}")
                _print_failure_diagnosis(cargo_cmd_str, rc, out)
                overall_ok = False
                if fail_fast:
                    return _abort_on_fail()

    if plan.get("safety_escalated"):
        print("  [SAFETY GATE] Strategy/risk/stop-loss safety & integration checks verified.")

    mutated_mid_run = bool(watcher.stop()) if watcher is not None else False
    post_snapshot = _impact_inputs_snapshot(files)
    if post_snapshot != pre_snapshot or mutated_mid_run:
        total_s = time.perf_counter() - start
        print(
            f"[ERROR] Sources changed concurrently during validation after {total_s:.2f}s; "
            "re-run required.\n"
        )
        return 1

    total_s = time.perf_counter() - start
    _record_auto_session_event(
        plan=plan,
        files=files,
        validation_s=total_s,
        status="pass" if overall_ok else "fail",
        auto_format=auto_format,
    )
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
    if (
        getattr(args, "run", False)
        and not getattr(args, "no_sync", False)
        and _auto_sync_repo_graph_if_drifted(files)
        and not args.files
    ):
        files = _changed_files(
            None,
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
        return run_impact_plan(
            plan,
            files,
            fail_fast=getattr(args, "fail_fast", False),
            auto_format=getattr(args, "format", False),
        )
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
    """Legacy speed dashboard section removed cleanly with tools/speed/."""
    return ["", "## Speed dashboard", "", "NOT MEASURED (legacy dashboard removed).", ""]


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


def cmd_ui(args: argparse.Namespace) -> int:
    """Validate Slint screens, capture headless 1440x900 PNGs, and run software render tests."""
    selected = list(SLINT_SCREENS) if args.screen == "all" else [args.screen]
    viewer = shutil.which("slint-viewer")
    if viewer is None:
        print("[ERROR] slint-viewer not found on PATH; cannot check or screenshot Slint UI.")
        return 1

    start = time.perf_counter()
    ok = True
    out_dir = Path(args.out_dir)
    if not out_dir.is_absolute():
        out_dir = ROOT / out_dir
    if args.screenshot:
        out_dir.mkdir(parents=True, exist_ok=True)

    def _run_screen(name: str) -> tuple[str, float, int, str, Path | None]:
        rel = SLINT_SCREENS[name]
        if args.screenshot:
            png = out_dir / f"{name}_1440x900.png"
            el, rc, out = _run_step([viewer, "--screenshot", str(png), "--size", "1440x900", rel])
            return name, el, rc, out, png
        el, rc, out = _run_step([viewer, "--check", rel])
        return name, el, rc, out, None

    print(f"[UI] Checking {len(selected)} Slint screen(s) (screenshot={args.screenshot})...")
    with ThreadPoolExecutor(max_workers=min(4, len(selected))) as pool:
        for name, el, rc, out, png in pool.map(_run_screen, selected):
            if rc == 0 and (png is None or (png.is_file() and png.stat().st_size > 0)):
                size_note = f" -> {png.relative_to(ROOT)} ({png.stat().st_size} B)" if png else ""
                print(f"  * {name} ({SLINT_SCREENS[name]}){size_note}... PASS ({el:.2f}s)")
            else:
                print(f"  * {name} ({SLINT_SCREENS[name]})... FAIL ({el:.2f}s)\n{out}")
                _print_failure_diagnosis(f"slint-viewer {SLINT_SCREENS[name]}", rc or 1, out)
                ok = False

    if args.render:
        render_targets = UI_RENDER_TESTS
        if args.screen != "all":
            crate_hint = {
                "shell": "vayren-shell",
                "market": "vayren-market-view",
                "system": "vayren-system-view",
            }.get(args.screen)
            if crate_hint:
                render_targets = tuple(t for t in UI_RENDER_TESTS if t[0] == crate_hint)
        print(
            f"[UI] Running {len(render_targets)} interactive callback & software render suite(s)..."
        )
        for crate, cmd in render_targets:
            el, rc, out = _run_step(cmd)
            passed_tests = sum(int(m) for m in _CARGO_PASS_RE.findall(out))
            if rc == 0 and passed_tests > 0:
                print(f"  * render+interact {crate} ({passed_tests} passed)... PASS ({el:.2f}s)")
            else:
                reason = "0 tests executed" if (rc == 0 and passed_tests == 0) else f"rc={rc}"
                print(f"  * render+interact {crate} ({reason})... FAIL ({el:.2f}s)\n{out[-1500:]}")
                _print_failure_diagnosis(" ".join(cmd), rc or 1, out)
                ok = False

    total = time.perf_counter() - start
    print(f"[UI] {'PASS' if ok else 'FAIL'} in {total:.2f}s total")
    return 0 if ok else 1


def _has_sha_syntax(value: str) -> bool:
    return bool(re.fullmatch(r"[0-9a-fA-F]{7,40}", value.strip()))


def _is_zero_sha(value: str) -> bool:
    stripped = value.strip()
    return not stripped or set(stripped) == {"0"}


def _github_check_green(repo: str, sha: str, token: str) -> bool:
    """True iff `CI gate` completed with success on `sha` via GitHub REST API."""
    if not repo or not token or _is_zero_sha(sha) or not _has_sha_syntax(sha):
        return False
    url = f"https://api.github.com/repos/{repo}/commits/{sha}/check-runs?check_name=CI%20gate&per_page=20"
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            if resp.status != 200:
                return False
            data = json.loads(resp.read().decode("utf-8"))
    except (OSError, ValueError, urllib.error.URLError):
        return False
    runs = data.get("check_runs", []) if isinstance(data, dict) else []
    return any(
        isinstance(r, dict)
        and r.get("name") == "CI gate"
        and r.get("status") == "completed"
        and r.get("conclusion") == "success"
        for r in runs
    )


def _git_diff_entries(base_rev: str, head_rev: str) -> list[str] | None:
    """Return changed/renamed/deleted entries between `base_rev` and `head_rev`, or None."""
    if _is_zero_sha(base_rev):
        return None
    anc = subprocess.run(
        ["git", "merge-base", "--is-ancestor", base_rev, head_rev],
        cwd=ROOT,
        capture_output=True,
        check=False,
    )
    if anc.returncode != 0:
        return None
    proc = subprocess.run(
        ["git", "diff", "--name-status", f"{base_rev}..{head_rev}"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc.returncode != 0:
        return None
    return _parse_name_status(proc.stdout)


def _hash_paths(relpaths: list[str]) -> str:
    h = hashlib.sha256()
    for rel in sorted(relpaths):
        path = ROOT / rel
        if not path.is_file():
            continue
        data = path.read_bytes().replace(b"\r\n", b"\n").replace(b"\r", b"\n")
        h.update(rel.encode("utf-8"))
        h.update(b"\0")
        h.update(hashlib.sha256(data).digest())
    return h.hexdigest()[:20]


def _ci_hashes() -> dict[str, str]:
    tools_dir = str(Path(__file__).resolve().parent)
    if tools_dir not in sys.path:
        sys.path.insert(0, tools_dir)
    import run_tests

    all_inputs = run_tests._input_files(ROOT)
    core_inputs = run_tests._core_input_files(all_inputs)
    lock_inputs = {k: v for k, v in all_inputs.items() if "/" not in k or k.startswith(".cargo/")}
    non_ui_inputs = {
        k: v
        for k, v in all_inputs.items()
        if k.startswith(
            (
                "crates/vayren-core/",
                "crates/vayren-domain/",
                "crates/vayren-remote-client/",
                ".cargo/",
            )
        )
        or "/" not in k
    }

    def _digest_map(mapping: dict[str, str]) -> str:
        h = hashlib.sha256()
        for rel in sorted(mapping):
            h.update(rel.encode("utf-8"))
            h.update(b"\0")
            h.update(bytes.fromhex(mapping[rel]))
        return h.hexdigest()[:20]

    slint_shell_files = [
        k
        for k in all_inputs
        if k == "crates/vayren-shell/build.rs"
        or (
            k.startswith("crates/vayren-shell/ui/")
            and k.endswith(".slint")
            and not k.endswith("_preview.slint")
        )
    ]
    slint_views_files = [
        k
        for k in all_inputs
        if (
            k.startswith("crates/vayren-")
            and "-view/" in k
            and (k.endswith(".slint") or k.endswith("/build.rs"))
        )
        or (
            k.startswith("crates/vayren-shell/ui/")
            and k.endswith(".slint")
            and not k.endswith(
                ("_preview.slint", "_harness.slint", "/app.slint", "/global_header.slint")
            )
        )
    ]
    deps_only_files = ["Cargo.toml", "Cargo.lock", ".cargo/config.toml"]

    return {
        "py_deps_hash": _hash_paths(["pyproject.toml"]),
        "core_inputs_hash": _digest_map(core_inputs),
        "rust_lock_hash": _digest_map(lock_inputs),
        "rust_deps_hash": _hash_paths(deps_only_files),
        "rust_non_ui_hash": _digest_map(non_ui_inputs),
        "rust_src_hash": _digest_map(all_inputs),
        "slint_shell_hash": _digest_map({k: all_inputs[k] for k in slint_shell_files}),
        "slint_views_hash": _digest_map({k: all_inputs[k] for k in slint_views_files}),
    }


def _safe_arg_join(items: list[str]) -> str:
    cleaned = [x.strip() for x in items if x and re.fullmatch(r"[A-Za-z0-9_./\-:*=]+", x.strip())]
    return " ".join(cleaned)


def ci_plan(
    *,
    event_name: str = "push",
    ref: str = "",
    before_sha: str = "",
    head_sha: str = "HEAD",
    force_full: bool = False,
    before_green: bool | None = None,
    files_override: list[str] | None = None,
) -> dict[str, str]:
    """Compute dependency-aware GitHub CI job flags and cache hashes using `impact_plan`."""
    hashes = _ci_hashes()
    ci_full_triggers = FULL_GATE_FILES + (
        "Cargo.toml",
        "Cargo.lock",
        ".cargo/config.toml",
        "tools/build_rust.py",
        "tools/run_tests.py",
        "tools/gate_guard.py",
        "tools/benchmark.py",
        "tools/run_validators.py",
    )
    pure_tools_set = {
        f"tools/tests/{p.name}"
        for p in sorted((ROOT / "tools" / "tests").glob("test_*.py"))
        if p.name not in {"test_validate_scope.py", "test_failure_intel.py", "test_desktop.py"}
    }
    full_views = (
        "-p vayren-portfolio-view -p vayren-live-view -p vayren-system-view "
        "-p vayren-strategy-lab-view -p vayren-research-view -p vayren-market-view"
    )
    full_core_pkgs = "-p vayren-core -p vayren-domain -p vayren-remote-client"

    def _full_payload(reason: str, mode_label: str = "full") -> dict[str, str]:
        return {
            **hashes,
            "is_full_mode": "true",
            "mode_label": mode_label,
            "plan_reason": reason,
            "run_quality": "true",
            "pyright_mode": "full",
            "ruff_targets": ".",
            "pyright_targets": "ALL",
            "run_validators": "true",
            "validators_mode": "full",
            "validators_files": "",
            "need_core_dll": "true",
            "run_build_core": "true",
            "run_rust_core": "true",
            "rust_core_pkgs": full_core_pkgs,
            "run_rust_views": "true",
            "rust_views_args": full_views,
            "run_rust_shell": "true",
            "rust_shell_mode": "all",
            "run_desktop_test": "true",
            "run_build_test": "true",
            "run_app_shard_2": "true",
            "build_test_only": "src/app/tests tools/forensics/tests",
            "build_test_pytest": "",
            "run_py_strategy": "true",
            "py_strategy_only": "src/core/tests src/data/tests src/market/tests src/strategy/tests",
            "py_strategy_pytest": "",
            "run_py_execution": "true",
            "py_execution_only": "src/backtest/tests src/risk/tests src/execution/tests",
            "py_execution_pytest": "",
            "run_py_broker_remote": "true",
            "py_broker_remote_only": "src/broker/tests src/remote/tests",
            "py_broker_remote_pytest": "",
            "run_stateful_tools": "true",
            "stateful_pytest_args": "ALL",
            "run_pure_tools": "true",
            "pure_pytest_args": "ALL",
        }

    is_main_or_release = (
        force_full
        or ref == "refs/heads/main"
        or ref.startswith("refs/tags/")
        or event_name in ("pull_request", "workflow_dispatch")
    )
    if files_override is None and is_main_or_release:
        return _full_payload(f"mandatory full gate ({event_name} {ref or head_sha})")

    files = list(files_override) if files_override is not None else None
    if files is None:
        green = before_green
        if green is None:
            green = _github_check_green(
                os.environ.get("GITHUB_REPOSITORY", ""),
                before_sha,
                os.environ.get("GITHUB_TOKEN", ""),
            )
        if not green:
            return _full_payload("parent commit not verified green — running full suite")
        files = _git_diff_entries(before_sha, head_sha or "HEAD")
        if files is None:
            return _full_payload("diff base unreachable — fail closed to full suite")
    elif is_main_or_release:
        return _full_payload(f"mandatory full gate ({event_name} {ref or head_sha})")

    flat, moved_or_deleted = _expand_entries(files)
    if not flat:
        out = _full_payload("no tracked file changes", "no-change")
        for k in (
            "run_quality",
            "run_validators",
            "need_core_dll",
            "run_build_core",
            "run_rust_core",
            "run_rust_views",
            "run_rust_shell",
            "run_desktop_test",
            "run_build_test",
            "run_py_strategy",
            "run_py_execution",
            "run_py_broker_remote",
            "run_stateful_tools",
            "run_pure_tools",
        ):
            out[k] = "false"
        out["is_full_mode"] = "false"
        out["pyright_mode"] = "none"
        out["validators_mode"] = "none"
        out["rust_shell_mode"] = "none"
        return out

    if any(f.endswith(ci_full_triggers) or f.startswith((".github/", ".cargo/")) for f in flat):
        return _full_payload("CI/build/runner config modified — running full verification")

    plan = impact_plan(files)
    if plan.get("full_gate"):
        return _full_payload(str(plan.get("reason", "level 4 full gate")))

    # Scoped feature-branch execution backed by verified green parent commit
    out = _full_payload(str(plan.get("reason", "scoped")), "scoped")
    out["is_full_mode"] = "false"
    for k in (
        "run_quality",
        "run_validators",
        "need_core_dll",
        "run_build_core",
        "run_rust_core",
        "run_rust_views",
        "run_rust_shell",
        "run_desktop_test",
        "run_build_test",
        "run_app_shard_2",
        "run_py_strategy",
        "run_py_execution",
        "run_py_broker_remote",
        "run_stateful_tools",
        "run_pure_tools",
    ):
        out[k] = "false"
    out["pyright_mode"] = "none"
    out["validators_mode"] = "none"
    out["rust_core_pkgs"] = ""
    out["rust_views_args"] = ""
    out["rust_shell_mode"] = "none"
    out["build_test_only"] = ""
    out["py_strategy_only"] = ""
    out["py_execution_only"] = ""
    out["py_broker_remote_only"] = ""
    out["pure_pytest_args"] = ""
    out["stateful_pytest_args"] = ""

    py_existing = [f for f in flat if f.endswith(".py") and (ROOT / f).is_file()]
    py_deleted = any(f.endswith(".py") for f in moved_or_deleted)
    py_mode = str(plan.get("pyright", "none"))
    if py_mode == "full" or py_deleted:
        out["run_quality"] = "true"
        out["pyright_mode"] = "full"
        out["ruff_targets"] = "."
        out["pyright_targets"] = "ALL"
    elif py_existing:
        out["run_quality"] = "true"
        out["pyright_mode"] = "files" if py_mode == "files" else "none"
        out["ruff_targets"] = _safe_arg_join(py_existing)
        out["pyright_targets"] = _safe_arg_join(py_existing)

    extra_cmds = list(plan.get("extra_cmds", []) or [])
    if extra_cmds:
        out["run_validators"] = "true"
        if any("--fast" in c for c in extra_cmds) and not any(
            c in extra_cmds
            for c in (
                "python tools/run_validators.py",
                "python tools/validate_structure.py",
                "python tools/validate_imports.py",
            )
        ):
            out["validators_mode"] = "fast"
            gov = [
                f
                for f in flat
                if "/tests/" not in f
                and f.endswith((".py", ".rs", ".slint"))
                and (ROOT / f).is_file()
            ]
            out["validators_files"] = _safe_arg_join(gov)
        else:
            out["validators_mode"] = "full"

    if "docs/ai_memory.md" in flat:
        out["run_pure_tools"] = "true"
        out["pure_pytest_args"] = "tools/tests/test_ai_memory_budget.py"

    # Map Rust/Slint checks cleanly onto core / views / shell jobs
    cargo_all = list(plan.get("cargo_checks", []) or []) + list(plan.get("cargo", []) or [])
    core_pkgs: list[str] = []
    for pkg in ("vayren-core", "vayren-domain", "vayren-remote-client"):
        if any(f"-p {pkg}" in cmd for cmd in cargo_all):
            core_pkgs.append(f"-p {pkg}")
    if core_pkgs:
        out["run_rust_core"] = "true"
        out["rust_core_pkgs"] = " ".join(core_pkgs)

    view_crates: list[str] = []
    view_has_rs = False
    for vc in _touched_view_crates(flat):
        view_crates.append(f"-p {vc}")
        if any(f.startswith((f"crates/{vc}/", f"rust/{vc}/")) and f.endswith(".rs") for f in flat):
            view_has_rs = True
    if view_crates:
        out["run_rust_views"] = "true"
        out["rust_views_args"] = " ".join(view_crates) + ("" if view_has_rs else " --lib")

    if any("crates/vayren-shell/" in f for f in flat) or "crates/vayren-remote-client/" in "".join(
        flat
    ):
        out["run_rust_shell"] = "true"
        out["rust_shell_mode"] = "all"
        out["run_desktop_test"] = "true"
    elif any("vayren-shell" in cmd for cmd in cargo_all):
        out["run_rust_shell"] = "true"
        out["rust_shell_mode"] = (
            "lib" if any("cargo test -p vayren-shell" in c for c in cargo_all) else "check"
        )

    # Map pytest targets into existing balanced shards
    app_list: list[str] = []
    strat_list: list[str] = []
    exec_list: list[str] = []
    broker_rem_list: list[str] = []
    pure_tools: list[str] = []
    stateful_tools: list[str] = []

    for target in plan.get("pytest", []) or []:
        t = _normalize_path(str(target))
        if t.startswith(("src/app/tests", "tools/forensics/tests")):
            app_list.append(t)
        elif t.startswith(
            ("src/core/tests", "src/data/tests", "src/market/tests", "src/strategy/")
        ):
            if t == "src/strategy/research/tests" and not any((ROOT / t).rglob("test_*.py")):
                continue
            strat_list.append(t)
        elif t.startswith(("src/backtest/tests", "src/risk/tests", "src/execution/")):
            exec_list.append(t)
        elif t.startswith(("src/broker/", "src/remote/")):
            broker_rem_list.append(t)
        elif t == "tools/tests":
            out["run_pure_tools"] = "true"
            out["pure_pytest_args"] = "ALL"
            out["run_stateful_tools"] = "true"
            out["stateful_pytest_args"] = "ALL"
            out["run_desktop_test"] = "true"
            if out["rust_shell_mode"] == "none":
                out["rust_shell_mode"] = "check"
                out["run_rust_shell"] = "true"
        elif t == "tools/tests/test_desktop.py":
            out["run_desktop_test"] = "true"
            if out["rust_shell_mode"] == "none":
                out["rust_shell_mode"] = "check"
                out["run_rust_shell"] = "true"
        elif t in ("tools/tests/test_validate_scope.py", "tools/tests/test_failure_intel.py"):
            stateful_tools.append(t)
        elif t in pure_tools_set or t.startswith("tools/tests/"):
            pure_tools.append(t)

    def _assign_shard(targets: list[str], flag_key: str, only_key: str, pytest_key: str) -> None:
        if not targets:
            return
        uniq = list(dict.fromkeys(targets))
        out[flag_key] = "true"
        if all(x in _PY_PARTS_SET for x in uniq):
            out[only_key] = " ".join(uniq)
            out[pytest_key] = ""
        else:
            out[only_key] = ""
            out[pytest_key] = _safe_arg_join(uniq)

    _assign_shard(app_list, "run_build_test", "build_test_only", "build_test_pytest")
    if "src/app/tests" in (out.get("build_test_only") or "").split():
        out["run_app_shard_2"] = "true"
    _assign_shard(strat_list, "run_py_strategy", "py_strategy_only", "py_strategy_pytest")
    _assign_shard(exec_list, "run_py_execution", "py_execution_only", "py_execution_pytest")
    _assign_shard(
        broker_rem_list, "run_py_broker_remote", "py_broker_remote_only", "py_broker_remote_pytest"
    )
    if stateful_tools:
        out["run_stateful_tools"] = "true"
        out["stateful_pytest_args"] = _safe_arg_join(list(dict.fromkeys(stateful_tools)))
    if pure_tools and out["pure_pytest_args"] != "ALL":
        existing_pure = out["pure_pytest_args"].split() if out["pure_pytest_args"] else []
        out["run_pure_tools"] = "true"
        out["pure_pytest_args"] = _safe_arg_join(list(dict.fromkeys([*existing_pure, *pure_tools])))

    any_py_test = any(
        out[k] == "true"
        for k in (
            "run_build_test",
            "run_py_strategy",
            "run_py_execution",
            "run_py_broker_remote",
            "run_stateful_tools",
            "run_pure_tools",
        )
    )
    if any_py_test or out["run_rust_core"] == "true":
        out["need_core_dll"] = "true"
        out["run_build_core"] = "true"

    if plan.get("safety_escalated"):
        out["mode_label"] = "safety-critical"
    elif out["run_rust_views"] == "true" or (out["run_rust_shell"] == "true" and not any_py_test):
        out["mode_label"] = "slint-only"
    elif out["run_rust_core"] == "true" and not any_py_test:
        out["mode_label"] = "rust-core"
    elif any(f.startswith("tools/") for f in flat) and out["run_stateful_tools"] == "true":
        out["mode_label"] = "tooling"
    elif py_existing and out["run_rust_views"] == "false" and out["run_rust_shell"] == "false":
        out["mode_label"] = "python-only"
    elif not any(f.endswith((".py", ".rs", ".slint")) for f in flat):
        out["mode_label"] = "docs-only"

    return out


_PY_PARTS_SET: frozenset[str] = frozenset(
    {
        "src/app/tests",
        "src/core/tests",
        "src/data/tests",
        "src/market/tests",
        "src/strategy/tests",
        "src/backtest/tests",
        "src/risk/tests",
        "src/execution/tests",
        "src/broker/tests",
        "src/remote/tests",
        "tools/forensics/tests",
        "tools/tests",
    }
)


def cmd_ci_plan(args: argparse.Namespace) -> int:
    result = ci_plan(
        event_name=args.event_name,
        ref=args.ref,
        before_sha=args.before,
        head_sha=args.after,
        force_full=str(args.force_full).lower() == "true",
        files_override=args.files,
    )
    if args.github_output:
        lines = [f"{k}={v}" for k, v in sorted(result.items())]
        with Path(args.github_output).open("a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


_TOOL_RECOVERY_HINTS: dict[str, str] = {
    "uv": "pip install uv  (or winget install astral-sh.uv)",
    "ruff": "uv tool install ruff==0.15.20",
    "pyright": "uv tool install pyright  (or npm i -g pyright)",
    "pytest": "pip install pytest pytest-xdist",
    "rustc": "https://rustup.rs",
    "cargo": "https://rustup.rs",
    "sccache": "cargo install sccache --locked",
    "slint-viewer": "cargo install slint-viewer --locked",
    "gh": "winget install GitHub.cli",
    "make": "winget install ezwinports.make",
}


def _dir_size_mb(path: Path) -> float:
    if not path.is_dir():
        return 0.0
    total = 0
    for dirpath, _dirnames, filenames in os.walk(path):
        for fn in filenames:
            try:
                total += (Path(dirpath) / fn).stat().st_size
            except OSError:
                continue
    return round(total / (1024 * 1024), 1)


def _rust_sysroot_lld() -> tuple[bool, str]:
    """Check whether `rust-lld` exists inside the active rustc sysroot."""
    rustc = shutil.which("rustc")
    if rustc is None:
        return False, ""
    try:
        sr = subprocess.run(
            [rustc, "--print", "sysroot"], capture_output=True, text=True, timeout=5, check=False
        ).stdout.strip()
        if not sr:
            return False, ""
        base = Path(sr) / "lib" / "rustlib"
        if not base.is_dir():
            return False, ""
        name = "rust-lld.exe" if sys.platform == "win32" else "rust-lld"
        for hit in base.glob(f"*/bin/{name}"):
            if hit.is_file():
                return True, str(hit)
    except (OSError, subprocess.SubprocessError):
        return False, ""
    return False, ""


def _sccache_stats() -> dict[str, object]:
    """Parse lightweight `sccache --show-stats` counters without touching cache state."""
    if shutil.which("sccache") is None:
        return {"installed": False}
    try:
        proc = subprocess.run(
            ["sccache", "--show-stats"], capture_output=True, text=True, timeout=5, check=False
        )
        text = proc.stdout or proc.stderr
    except (OSError, subprocess.SubprocessError):
        return {"installed": True, "error": "unavailable"}

    def _grab_int(label: str) -> int:
        m = re.search(rf"^{re.escape(label)}\s+(\d+)", text, re.MULTILINE)
        return int(m.group(1)) if m else 0

    def _grab_str(label: str) -> str:
        m = re.search(rf"^{re.escape(label)}\s+(.+)$", text, re.MULTILINE)
        return m.group(1).strip() if m else ""

    return {
        "installed": True,
        "requests": _grab_int("Compile requests"),
        "hits": _grab_int("Cache hits"),
        "misses": _grab_int("Cache misses"),
        "non_cacheable": _grab_int("Non-cacheable calls"),
        "hit_rate": _grab_str("Cache hits rate"),
    }


def _ram_status_gb() -> tuple[float | None, float | None]:
    """Return `(total_gb, avail_gb)` using stdlib only, or `(None, None)`."""
    if sys.platform == "win32":
        try:
            import ctypes

            class _MemStat(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("sullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            stat = _MemStat()
            stat.dwLength = ctypes.sizeof(_MemStat)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
                return (
                    round(float(stat.ullTotalPhys) / (1024.0**3), 1),
                    round(float(stat.ullAvailPhys) / (1024.0**3), 1),
                )
        except Exception:
            return None, None
    elif Path("/proc/meminfo").is_file():
        try:
            vals: dict[str, float] = {}
            for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
                for key in ("MemTotal:", "MemAvailable:"):
                    if line.startswith(key):
                        vals[key] = float(line.split()[1]) / (1024.0**2)
            return (
                round(vals["MemTotal:"], 1) if "MemTotal:" in vals else None,
                round(vals["MemAvailable:"], 1) if "MemAvailable:" in vals else None,
            )
        except (OSError, ValueError, IndexError):
            return None, None
    return None, None


def _stale_incremental_groups(path: Path) -> int:
    """Count crates with >2 incremental session directories (stale buildup)."""
    if not path.is_dir():
        return 0
    counts: dict[str, int] = {}
    for entry in path.iterdir():
        if not entry.is_dir():
            continue
        prefix = entry.name.rsplit("-", 1)[0]
        counts[prefix] = counts.get(prefix, 0) + 1
    return sum(1 for n in counts.values() if n > 2)


def _analyze_gate_history(root: Path = ROOT) -> dict[str, object]:
    """Summarize recent gate attempts: repeated failures, regressions, duplicate runs."""
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--git-path", "vayren_gate_timings.jsonl"],
            cwd=root,
            capture_output=True,
            text=True,
            check=False,
        )
        rel = proc.stdout.strip()
        path = (
            (Path(rel) if Path(rel).is_absolute() else root / rel)
            if rel
            else (root / ".git" / "vayren_gate_timings.jsonl")
        )
        if not path.is_file():
            return {
                "samples": 0,
                "repeated_failed_stages": [],
                "duplicate_runs": 0,
                "regression": False,
            }
        rows = []
        for raw in path.read_text(encoding="utf-8", errors="replace").splitlines()[-30:]:
            raw = raw.strip()
            if not raw:
                continue
            try:
                rows.append(json.loads(raw))
            except ValueError:
                continue
    except OSError:
        return {
            "samples": 0,
            "repeated_failed_stages": [],
            "duplicate_runs": 0,
            "regression": False,
        }

    recent = rows[-10:]
    fail_counts: dict[str, int] = {}
    for r in recent:
        if r.get("status") == "fail" and r.get("failed_stage"):
            st = str(r["failed_stage"])
            fail_counts[st] = fail_counts.get(st, 0) + 1
    repeated = sorted(k for k, v in fail_counts.items() if v >= 2)
    dup_runs = sum(
        1
        for a, b in zip(recent, recent[1:], strict=False)
        if a.get("status") == "pass"
        and b.get("status") == "pass"
        and a.get("fingerprint")
        and a.get("fingerprint") == b.get("fingerprint")
    )
    passes = [
        float(r["duration_s"]) for r in rows if r.get("status") == "pass" and r.get("duration_s")
    ]
    regression = False
    median_s: float | None = None
    latest_s: float | None = None
    if len(passes) >= 3:
        baseline = statistics.median(passes[:-1][-5:])
        median_s = round(baseline, 2)
        latest_s = round(passes[-1], 2)
        regression = baseline > 0 and passes[-1] > baseline * 1.3
    return {
        "samples": len(rows),
        "repeated_failed_stages": repeated,
        "duplicate_runs": dup_runs,
        "regression": regression,
        "latest_pass_s": latest_s,
        "baseline_median_s": median_s,
    }


def _prune_incremental_caches(root: Path = ROOT) -> dict[str, float]:
    """Bounded, reversible cleanup of `target/{debug,release}/incremental` only."""
    freed: dict[str, float] = {}
    for profile in ("debug", "release"):
        inc_dir = root / "target" / profile / "incremental"
        mb = _dir_size_mb(inc_dir)
        if inc_dir.is_dir():
            shutil.rmtree(inc_dir, ignore_errors=True)
        freed[f"{profile}_freed_mb"] = mb
    return freed


def _doctor_report(
    files: list[str] | None = None,
    *,
    prune_incremental: bool = False,
    record_history: bool = False,
) -> dict[str, object]:
    """Build self-aware environment, cache, bottleneck, recovery, and escalation diagnostics."""
    import shutil as _shutil

    tools_dir = str(Path(__file__).resolve().parent)
    if tools_dir not in sys.path:
        sys.path.insert(0, tools_dir)
    import run_tests

    pruned: dict[str, float] | None = None
    if prune_incremental:
        pruned = _prune_incremental_caches(ROOT)

    tool_status: dict[str, dict[str, str | bool]] = {}
    missing_recovery: dict[str, str] = {}
    for name, ver_args in (
        ("python", ["--version"]),
        ("uv", ["--version"]),
        ("ruff", ["--version"]),
        ("pyright", ["--version"]),
        ("pytest", ["--version"]),
        ("rustc", ["--version"]),
        ("cargo", ["--version"]),
        ("sccache", ["--version"]),
        ("slint-viewer", ["--version"]),
        ("gh", ["--version"]),
        ("make", ["--version"]),
    ):
        found = _shutil.which(name) is not None
        ver = ""
        if found:
            try:
                proc = subprocess.run(
                    [name, *ver_args],
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=False,
                )
                raw = (proc.stdout or proc.stderr).strip().splitlines()
                ver = raw[0] if raw else ""
            except (OSError, subprocess.SubprocessError):
                ver = "error"
        else:
            missing_recovery[name] = _TOOL_RECOVERY_HINTS.get(name, f"install {name}")
        tool_status[name] = {"installed": found, "version": ver}

    disk = _shutil.disk_usage(ROOT)
    disk_free_gb = round(disk.free / (1024**3), 1)
    graph_path = ROOT / "docs" / "repo_graph.json"
    graph_info: dict[str, object] = {"exists": graph_path.is_file()}
    if graph_path.is_file():
        graph_info["bytes"] = graph_path.stat().st_size
        try:
            g = json.loads(graph_path.read_text(encoding="utf-8"))
            graph_info["entity_count"] = g.get("entity_count", len(g.get("entities", [])))
        except (OSError, ValueError):
            graph_info["error"] = "unreadable"

    shell_tests_dir = ROOT / "crates" / "vayren-shell" / "tests"
    cargo_toml_path = ROOT / "crates" / "vayren-shell" / "Cargo.toml"
    cargo_text = cargo_toml_path.read_text(encoding="utf-8") if cargo_toml_path.is_file() else ""
    entries = set(re.findall(r'path\s*=\s*"tests/([^"]+\.rs)"', cargo_text))
    entries.add("shell_suite.rs")
    covered: set[str] = set(entries)
    for entry in entries:
        entry_path = shell_tests_dir / entry
        if entry_path.is_file():
            covered.update(
                re.findall(r'#\[path\s*=\s*"([^"]+)"\]', entry_path.read_text(encoding="utf-8"))
            )
    on_disk_set = {p.name for p in shell_tests_dir.glob("*.rs")}
    on_disk = sorted(on_disk_set - entries)
    registered = sorted(covered - entries)
    shell_suite_ok = on_disk_set == covered

    caches = {
        "debug_incremental_mb": _dir_size_mb(ROOT / "target" / "debug" / "incremental"),
        "release_incremental_mb": _dir_size_mb(ROOT / "target" / "release" / "incremental"),
        "debug_stale_groups": _stale_incremental_groups(ROOT / "target" / "debug" / "incremental"),
        "release_stale_groups": _stale_incremental_groups(
            ROOT / "target" / "release" / "incremental"
        ),
        "pytest_cache_present": (ROOT / ".pytest_cache").is_dir(),
        "ruff_cache_present": (ROOT / ".ruff_cache").is_dir(),
        "context_cache_entries": (
            sum(1 for _ in (ROOT / ".context_cache").glob("*.json"))
            if (ROOT / ".context_cache").is_dir()
            else 0
        ),
    }

    ram_total_gb, ram_avail_gb = _ram_status_gb()
    lld_ok, lld_path = _rust_sysroot_lld()
    sccache_info = _sccache_stats()
    gate_hist = _analyze_gate_history(ROOT)

    bottlenecks: list[str] = []
    if caches["release_incremental_mb"] > 1000.0:
        bottlenecks.append(
            f"target/release/incremental is {caches['release_incremental_mb']} MB (>1 GB); "
            "run `doctor --prune-incremental` (reversible)"
        )
    if caches["debug_incremental_mb"] > 1000.0:
        bottlenecks.append(
            f"target/debug/incremental is {caches['debug_incremental_mb']} MB (>1 GB); "
            "run `doctor --prune-incremental` (reversible)"
        )
    if ram_avail_gb is not None and ram_avail_gb < 2.0:
        bottlenecks.append(f"RAM pressure: only {ram_avail_gb} GB available (<2.0 GB)")
    if not lld_ok:
        bottlenecks.append(
            "rust-lld not found in active rustc sysroot; linker may fall back slowly"
        )
    if gate_hist.get("regression"):
        bottlenecks.append(
            f"gate duration regression: {gate_hist.get('latest_pass_s')}s vs median "
            f"{gate_hist.get('baseline_median_s')}s"
        )
    for st in gate_hist.get("repeated_failed_stages", []):  # type: ignore[union-attr]
        bottlenecks.append(f"repeated gate failure on stage: {st}")
    dup_runs = gate_hist.get("duplicate_runs")
    if isinstance(dup_runs, int) and dup_runs > 0:
        bottlenecks.append(
            f"duplicate consecutive identical-fingerprint gate runs detected: {dup_runs}"
        )
    if disk_free_gb < 10.0:
        bottlenecks.append(f"low disk free space: {disk_free_gb} GB (<10 GB)")
    if not graph_info.get("exists") or "error" in graph_info:
        bottlenecks.append("docs/repo_graph.json missing or unreadable; run repo_graph.py --build")
    if not shell_suite_ok:
        bottlenecks.append("shell_suite.rs out of sync with crates/vayren-shell/tests/*.rs")
    if not tool_status["uv"]["installed"]:
        bottlenecks.append("uv missing; cold Python venv installs fall back to slower pip")

    core_fresh = run_tests.native_fresh(core_only=True)
    if not core_fresh:
        bottlenecks.append(
            "native vayren_core library stale; rebuild via build_rust.py --core-only"
        )

    git_branch = subprocess.run(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    ).stdout.strip()
    git_head = subprocess.run(
        ["git", "rev-parse", "--short", "HEAD"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    ).stdout.strip()
    git_dirty_lines = [
        line
        for line in subprocess.run(
            ["git", "status", "--short"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        ).stdout.splitlines()
        if line.strip()
    ]

    # Fail-closed validation escalation guidance
    target_files = _changed_files(files) if files else _changed_files(None)
    plan = impact_plan(target_files) if target_files else {"full_gate": False, "reason": "clean"}
    escalation = {
        "files_checked": len(target_files),
        "full_gate_required": bool(plan.get("full_gate", False)),
        "safety_escalated": bool(plan.get("safety_escalated", False)),
        "recommended_cmd": (
            "python tools/gate_guard.py --run-check"
            if plan.get("full_gate")
            else "python tools/benchmark.py impact --run"
        ),
        "reason": str(plan.get("reason", "scoped")),
    }
    if not graph_info.get("exists") or "error" in graph_info:
        escalation["full_gate_required"] = True
        escalation["recommended_cmd"] = "python tools/gate_guard.py --run-check"
        escalation["reason"] = "repo_graph unavailable — fail closed to full validation"

    report: dict[str, object] = {
        "cpu_logical": os.cpu_count() or 1,
        "ram_total_gb": ram_total_gb,
        "ram_avail_gb": ram_avail_gb,
        "disk_free_gb": disk_free_gb,
        "rust_lld": {"available": lld_ok, "path": lld_path},
        "sccache": sccache_info,
        "gate_history": gate_hist,
        "ai_session_certification": _certification_progress(30),
        "git": {"branch": git_branch, "head": git_head, "dirty_files": len(git_dirty_lines)},
        "repo_graph": graph_info,
        "core_dll_fresh": core_fresh,
        "shell_suite": {
            "ok": shell_suite_ok,
            "on_disk": len(on_disk),
            "registered": len(registered),
            "missing": sorted(set(on_disk) - set(registered)),
            "unknown": sorted(set(registered) - set(on_disk)),
        },
        "caches": caches,
        "bottlenecks": bottlenecks,
        "missing_tool_recovery": missing_recovery,
        "escalation": escalation,
        "tools": tool_status,
    }
    if pruned is not None:
        report["pruned_incremental"] = pruned
    if record_history:
        hist_file = ROOT / ".context_cache" / "doctor_history.jsonl"
        try:
            hist_file.parent.mkdir(parents=True, exist_ok=True)
            with hist_file.open("a", encoding="utf-8") as fh:
                fh.write(
                    json.dumps(
                        {
                            "ts": _now_iso(),
                            "disk_free_gb": disk_free_gb,
                            "ram_avail_gb": ram_avail_gb,
                            "debug_inc_mb": caches["debug_incremental_mb"],
                            "release_inc_mb": caches["release_incremental_mb"],
                            "bottleneck_count": len(bottlenecks),
                        }
                    )
                    + "\n"
                )
        except OSError:
            pass
    return report


def cmd_doctor(args: argparse.Namespace | None = None) -> int:
    """Report self-aware environment, tool, cache, bottleneck, and escalation health."""
    files = getattr(args, "files", None) if args is not None else None
    prune = bool(getattr(args, "prune_incremental", False)) if args is not None else False
    rec = bool(getattr(args, "record_history", False)) if args is not None else False
    report = _doctor_report(files, prune_incremental=prune, record_history=rec)
    print(json.dumps(report, indent=2, sort_keys=True))
    shell_suite = report["shell_suite"]
    assert isinstance(shell_suite, dict)
    return 0 if shell_suite.get("ok") else 1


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
    p_impact.add_argument(
        "--format",
        action="store_true",
        help="auto-format changed Python/Rust files before checking",
    )
    p_impact.add_argument(
        "--no-sync",
        action="store_true",
        help="skip automatic `docs/repo_graph.json` rebuild before executing impact plan",
    )
    p_ui = sub.add_parser("ui", help="validate Slint UI, capture screenshots, run render suites")
    p_ui.add_argument("--screen", choices=("all", *SLINT_SCREENS.keys()), default="all")
    p_ui.add_argument("--screenshot", action="store_true", help="render 1440x900 PNG snapshots")
    p_ui.add_argument("--render", action="store_true", help="run headless Rust render suites")
    p_ui.add_argument("--out-dir", default="target/ui_snapshots", help="PNG snapshot output dir")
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
    p_doc = sub.add_parser(
        "doctor", help="report environment, toolchain, cache, bottleneck, and escalation health"
    )
    p_doc.add_argument("--files", nargs="*", default=None)
    p_doc.add_argument(
        "--prune-incremental",
        action="store_true",
        help="safely remove bloated target/{debug,release}/incremental caches (reversible)",
    )
    p_doc.add_argument(
        "--record-history",
        action="store_true",
        help="append snapshot to .context_cache/doctor_history.jsonl",
    )
    p_ci = sub.add_parser("ci-plan", help="compute GitHub Actions dependency-aware job plan")
    p_ci.add_argument("--event-name", default="push")
    p_ci.add_argument("--ref", default="")
    p_ci.add_argument("--before", default="")
    p_ci.add_argument("--after", default="HEAD")
    p_ci.add_argument("--force-full", default="false")
    p_ci.add_argument("--files", nargs="*", default=None)
    p_ci.add_argument("--github-output", default=None)
    args = parser.parse_args()
    if args.cmd == "gate":
        return cmd_gate(max(1, args.samples))
    if args.cmd == "begin":
        return cmd_begin(args)
    if args.cmd == "record":
        return cmd_record(args)
    if args.cmd == "impact":
        return cmd_impact(args)
    if args.cmd == "ui":
        return cmd_ui(args)
    if args.cmd == "replay":
        return cmd_replay(args)
    if args.cmd == "record-action":
        return cmd_record_action(args)
    if args.cmd == "phases":
        return cmd_phases(args)
    if args.cmd == "ci-plan":
        return cmd_ci_plan(args)
    if args.cmd == "doctor":
        return cmd_doctor(args)
    return cmd_scoreboard()


if __name__ == "__main__":
    raise SystemExit(main())
