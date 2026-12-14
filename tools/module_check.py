"""Module-level check runner — Level 2 of the 3-level testing workflow.

Runs COMPLETE test suites for all affected modules (and their downstream
consumers) alongside parallel governance validators, scoped/full pyright, and
Rust crate checks/tests. Never drops slow/integration tests (zero ``-m "not slow"``).

Execution stages (failure-first & mutation-isolated):
  Stage 1: Lint & format checks (ruff check/format + cargo fmt --check)
  Stage 2: Parallel governance validators (run_validators.py) + cargo check
  Stage 3: Scoped/full pyright + complete pytest suites (xdist loadfile where
           safe; serial for timing-sensitive app/remote; pure tools tests)
  Stage 4: Isolated stateful mutator tests (test_validate_scope/test_failure_intel)
           and Rust crate unit/integration tests

Safety & Governance:
  - Changes touching strategy, risk, stop-loss, execution, or live broker
    safety mandatorily execute COMPLETE ``risk``, ``strategy``, ``execution``
    suites plus ``cargo test -p vayren-core --lib``.
  - Worktree & concurrent WIP aware via ``--files``, ``--staged``, ``--base``.

Usage::

    python tools/module_check.py
    python tools/module_check.py --modules broker execution
    python tools/module_check.py --base main --fail-fast
    python tools/module_check.py --all-python
"""

from __future__ import annotations

import argparse
import importlib.util
import os
import shutil
import subprocess
import sys
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOLS_DIR = ROOT / "tools"
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

from benchmark import (  # noqa: E402
    DOMAIN_TESTS,
    PUBLIC_FRAGMENTS,
    REVERSE_DEPS,
    RUST_CHECKS,
    RUST_DEPS,
    RUST_ORDER,
    _changed_files,
    _domain_of,
    _is_runtime_noise,
    _print_failure_diagnosis,
    _pytest_summary,
    requires_safety_escalation,
)
from build_rust import _lib_name  # noqa: E402
from run_tests import native_fresh  # noqa: E402

# Domains safe for pytest-xdist loadfile parallelization.
# app (latency benchmark) & remote (socket sequence replay) run serially.
XDIST_DOMAINS = frozenset(
    {"core", "data", "market", "strategy", "backtest", "risk", "execution", "broker"}
)
SERIAL_DOMAINS = frozenset({"remote"})
SAFETY_DOMAINS = frozenset({"strategy", "risk", "execution"})

TEST_ORDER: tuple[str, ...] = (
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
)

# Stateful live-tree mutator suites must never run alongside pyright/validators/readers.
STATEFUL_MUTATOR_TESTS: tuple[str, ...] = (
    "tools/tests/test_validate_scope.py",
    "tools/tests/test_failure_intel.py",
)

RUST_MODULE_TESTS: dict[str, list[str]] = {
    "rust-core": ["cargo", "test", "-p", "vayren-core"],
    "rust-domain": ["cargo", "test", "-p", "vayren-domain"],
    "rust-remote": ["cargo", "test", "-p", "vayren-remote-client"],
    "rust-ui": ["cargo", "test", "-p", "vayren-shell", "--all-targets"],
}

RUST_MODULE_ALIASES: dict[str, str] = {
    "vayren-core": "rust-core",
    "vayren-domain": "rust-domain",
    "vayren-remote-client": "rust-remote",
    "vayren-shell": "rust-ui",
    "rust-core": "rust-core",
    "rust-domain": "rust-domain",
    "rust-remote": "rust-remote",
    "rust-ui": "rust-ui",
}


@dataclass(frozen=True)
class ModulePlan:
    """Resolved execution plan for Level 2 module check."""

    domains: tuple[str, ...]
    rust_domains: tuple[str, ...]
    include_tools: bool
    safety_escalated: bool
    full_pyright: bool
    pyright_dirs: tuple[str, ...]
    lint_targets: tuple[str, ...]


@dataclass(frozen=True)
class StepResult:
    """Captured result from one subprocess command."""

    label: str
    cmd: tuple[str, ...]
    returncode: int
    elapsed_s: float
    output: str
    passed_count: int | None = None
    failed_count: int | None = None


def _pure_tools_test_targets() -> list[str]:
    """Return all pure tools test targets (everything except stateful mutators)."""
    targets = ["tools/forensics/tests"]
    mutators = {Path(p).name for p in STATEFUL_MUTATOR_TESTS}
    tests_dir = ROOT / "tools" / "tests"
    if tests_dir.is_dir():
        for path in sorted(tests_dir.glob("test_*.py")):
            if path.name not in mutators:
                targets.append(f"tools/tests/{path.name}")
    return targets


def _stateful_mutator_targets() -> list[str]:
    return [p for p in STATEFUL_MUTATOR_TESTS if (ROOT / p).is_file()]


def resolve_plan(
    *,
    modules: list[str] | None = None,
    files: list[str] | None = None,
    staged: bool = False,
    base: str | None = None,
    all_python: bool = False,
) -> tuple[ModulePlan | None, list[str]]:
    """Compute affected domains, Rust crates, pyright scope, and safety escalations."""
    changed: list[str] = []
    domains: set[str] = set()
    rust_domains: set[str] = set()
    include_tools = False
    safety = False
    full_pyright = all_python

    if all_python:
        domains = set(DOMAIN_TESTS.keys())
        include_tools = True
        safety = True
    elif modules:
        for mod in modules:
            norm = mod.strip().lower()
            if norm in RUST_MODULE_ALIASES:
                rust_domains.update(RUST_DEPS[RUST_MODULE_ALIASES[norm]])
            elif norm in ("tools", "scripts"):
                include_tools = True
                full_pyright = True
            elif norm in REVERSE_DEPS:
                domains.update(REVERSE_DEPS[norm])
            elif norm in DOMAIN_TESTS:
                domains.add(norm)
            else:
                print(f"  warn: unknown module '{mod}', expanding to all Python domains")
                domains = set(DOMAIN_TESTS.keys())
                full_pyright = True
        if domains & SAFETY_DOMAINS or "rust-core" in rust_domains:
            safety = True
    else:
        changed = _changed_files(files, staged=staged, base=base)
        if not changed:
            return None, []
        flat = [f.replace("\\", "/") for f in changed if not _is_runtime_noise(f)]
        if not flat:
            return None, []
        for f in flat:
            if f.startswith(("tools/", "scripts/")):
                include_tools = True
                full_pyright = True
                continue
            d = _domain_of(f)
            if d in REVERSE_DEPS:
                domains.update(REVERSE_DEPS[d])
            elif d in RUST_DEPS:
                rust_domains.update(RUST_DEPS[d])
        if requires_safety_escalation(flat) or bool(domains & SAFETY_DOMAINS):
            safety = True
        if any(frag in f for f in flat for frag in PUBLIC_FRAGMENTS if "/tests/" not in f):
            full_pyright = True
        if not domains and not rust_domains and not include_tools:
            # Unrecognized repo config / root files: test everything conservatively.
            domains = set(DOMAIN_TESTS.keys())
            rust_domains = set(RUST_ORDER)
            include_tools = True
            full_pyright = True
            safety = True

    if safety:
        domains.update(SAFETY_DOMAINS)
        rust_domains.add("rust-core")

    ordered_domains = tuple(d for d in TEST_ORDER if d in domains)
    ordered_rust = tuple(r for r in RUST_ORDER if r in rust_domains)

    pyright_dirs = (
        ()
        if full_pyright
        else tuple(f"src/{d}" for d in ordered_domains if (ROOT / f"src/{d}").is_dir())
    )
    if changed and not all_python and not modules:
        lint_list = [f for f in changed if f.endswith(".py") and (ROOT / f).is_file()]
        lint_targets = tuple(lint_list)
    else:
        lint_list = [f"src/{d}" for d in ordered_domains if (ROOT / f"src/{d}").is_dir()]
        if include_tools:
            lint_list.append("tools")
        lint_targets = tuple(lint_list) if lint_list else (".",)

    return (
        ModulePlan(
            domains=ordered_domains,
            rust_domains=ordered_rust,
            include_tools=include_tools,
            safety_escalated=safety,
            full_pyright=full_pyright,
            pyright_dirs=pyright_dirs,
            lint_targets=lint_targets,
        ),
        changed,
    )


def _check_dll_lock_warning() -> str | None:
    """Detect active Windows file lock on target/release/vayren_core.dll without altering it."""
    if not sys.platform.startswith("win"):
        return None
    lib = ROOT / "target" / "release" / _lib_name()
    if not lib.is_file():
        return None
    try:
        with open(lib, "a+b"):
            return None
    except PermissionError:
        return (
            f"Windows DLL lock detected on {lib} (is vayren-shell.exe running?). "
            "`cargo test --lib` still works, but rebuilding vayren_core.dll needs closing the UI."
        )
    except OSError:
        return None


def _step_env(cmd: list[str], extra_env: dict[str, str] | None = None) -> dict[str, str]:
    env = os.environ.copy()
    if extra_env:
        env.update(extra_env)
    if cmd and cmd[0] == "cargo" and "RUSTC_WRAPPER" not in env and shutil.which("sccache"):
        env["RUSTC_WRAPPER"] = "sccache"
    return env


def _run_step(
    label: str, cmd: list[str], *, is_pytest: bool = False, extra_env: dict[str, str] | None = None
) -> StepResult:
    t0 = time.perf_counter()
    proc = subprocess.run(
        cmd,
        cwd=ROOT,
        env=_step_env(cmd, extra_env),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    elapsed = time.perf_counter() - t0
    out = (proc.stdout or "") + (("\n" + proc.stderr) if proc.stderr else "")
    passed = failed = None
    if is_pytest:
        passed, failed = _pytest_summary(out)
    return StepResult(
        label=label,
        cmd=tuple(cmd),
        returncode=proc.returncode,
        elapsed_s=elapsed,
        output=out.strip(),
        passed_count=passed,
        failed_count=failed,
    )


def _pytest_cmd_for_domain(domain: str, *, parallel: bool, fail_fast: bool) -> list[str]:
    paths = DOMAIN_TESTS[domain].split()
    cmd = [sys.executable, "-m", "pytest", *paths, "-q", "--no-header", "-p", "no:cacheprovider"]
    if parallel and domain in XDIST_DOMAINS and importlib.util.find_spec("xdist") is not None:
        cmd.extend(["-n", "auto", "--dist", "loadfile"])
    if fail_fast:
        cmd.append("-x")
    return cmd


def _step_ok(res: StepResult) -> bool:
    return res.returncode == 0


def _print_result(res: StepResult) -> bool:
    ok = _step_ok(res)
    if res.passed_count is not None:
        detail = f"{res.passed_count} passed in {res.elapsed_s:.2f}s"
        if res.returncode != 0 and ok:
            detail += f", rc={res.returncode} teardown flake"
    else:
        detail = f"{res.elapsed_s:.2f}s"
    tag = "PASS" if ok else f"FAIL(rc={res.returncode})"
    print(f"  [{tag:<12}] {res.label:<28} ({detail})", flush=True)
    if not ok and res.output:
        tail = res.output[-2000:] if len(res.output) > 2000 else res.output
        print(tail, flush=True)
        _print_failure_diagnosis(" ".join(res.cmd), res.returncode, res.output)
    return ok


def run_module_check(
    plan: ModulePlan,
    *,
    fail_fast: bool = False,
    parallel: bool = True,
    include_scope_stats: bool = False,
) -> int:
    """Execute staged failure-first Level 2 checks."""
    start_total = time.perf_counter()
    overall_ok = True

    print(
        f"\n[MODULE CHECK] Python domains={list(plan.domains) or ['none']} "
        f"| Rust={list(plan.rust_domains) or ['none']} "
        f"| tools={plan.include_tools} | safety_escalated={plan.safety_escalated}"
    )

    # ── Stage 1: Fast Lint & Format (failure-first, <1s) ─────────
    print("\n-- Stage 1: Lint & Format --")
    stage1_tasks: list[tuple[str, list[str]]] = []
    if plan.lint_targets:
        stage1_tasks.append(
            ("ruff check", ["ruff", "check", "--force-exclude", *plan.lint_targets])
        )
        stage1_tasks.append(
            (
                "ruff format --check",
                ["ruff", "format", "--check", "--force-exclude", *plan.lint_targets],
            )
        )
    if plan.rust_domains:
        stage1_tasks.append(
            (
                "cargo fmt --check",
                ["cargo", "fmt", "--manifest-path", "Cargo.toml", "--all", "--", "--check"],
            )
        )

    for label, cmd in stage1_tasks:
        res = _run_step(label, cmd)
        if not _print_result(res):
            overall_ok = False
            if fail_fast:
                print(
                    f"\n[FAIL-FAST] Aborted in Stage 1 ({time.perf_counter() - start_total:.2f}s)"
                )
                return 1

    # ── Stage 2: Parallel Governance Validators + cargo check ────
    print("\n-- Stage 2: Governance Validators & Rust Check --")
    if plan.rust_domains and (lock_warn := _check_dll_lock_warning()):
        print(f"  [WARN] {lock_warn}")
    stage2_tasks: list[tuple[str, list[str]]] = []
    val_cmd = [sys.executable, "tools/run_validators.py"]
    if fail_fast:
        val_cmd.append("--fail-fast")
    if include_scope_stats:
        val_cmd.append("--include-scope-stats")
    stage2_tasks.append(("validators (parallel)", val_cmd))

    for rd in plan.rust_domains:
        if rd in RUST_CHECKS:
            stage2_tasks.append((f"cargo check {rd}", RUST_CHECKS[rd].split()))

    max_w = len(stage2_tasks) if parallel else 1
    with ThreadPoolExecutor(max_workers=max(1, max_w)) as pool:
        futs = [pool.submit(_run_step, label, cmd) for label, cmd in stage2_tasks]
        pending = set(futs)
        while pending:
            done, pending = wait(pending, return_when=FIRST_COMPLETED)
            for fut in done:
                res = fut.result()
                if not _print_result(res):
                    overall_ok = False
                    if fail_fast:
                        for rem in pending:
                            rem.cancel()
                        dt = time.perf_counter() - start_total
                        print(f"\n[FAIL-FAST] Aborted in Stage 2 ({dt:.2f}s)")
                        return 1

    # ── Stage 3: Typecheck + Complete Module Pytest Suites ───────
    print("\n-- Stage 3: Typecheck & Complete Module Suites --")
    stage3_jobs: list[tuple[str, list[str], bool]] = []
    if plan.full_pyright:
        stage3_jobs.append(("pyright --threads", ["pyright", "--threads"], False))
    elif plan.pyright_dirs:
        stage3_jobs.append(("pyright scoped", ["pyright", "--threads", *plan.pyright_dirs], False))

    for domain in plan.domains:
        if domain not in DOMAIN_TESTS:
            continue
        cmd = _pytest_cmd_for_domain(domain, parallel=parallel, fail_fast=fail_fast)
        tag = "parallel" if (parallel and domain in XDIST_DOMAINS) else "serial"
        stage3_jobs.append((f"pytest {domain} ({tag})", cmd, True))

    if plan.include_tools:
        pure_targets = _pure_tools_test_targets()
        cmd = [
            sys.executable,
            "-m",
            "pytest",
            *pure_targets,
            "-q",
            "--no-header",
            "-p",
            "no:cacheprovider",
        ]
        if parallel and importlib.util.find_spec("xdist") is not None:
            cmd.extend(["-n", "auto", "--dist", "loadfile"])
        if fail_fast:
            cmd.append("-x")
        stage3_jobs.append(("pytest tools (pure)", cmd, True))

    if stage3_jobs:
        included = ",".join(f"src/{d}/tests" for d in plan.domains if d in DOMAIN_TESTS)
        py_extra_env = {"VAYREN_INCLUDED_SUITES": included} if included else None
        workers = min(4, len(stage3_jobs)) if parallel else 1
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = [
                pool.submit(
                    _run_step,
                    label,
                    cmd,
                    is_pytest=is_py,
                    extra_env=py_extra_env if is_py else None,
                )
                for label, cmd, is_py in stage3_jobs
            ]
            pending = set(futs)
            while pending:
                done, pending = wait(pending, return_when=FIRST_COMPLETED)
                for fut in done:
                    res = fut.result()
                    if not _print_result(res):
                        overall_ok = False
                        if fail_fast:
                            for rem in pending:
                                rem.cancel()
                            dt = time.perf_counter() - start_total
                            print(f"\n[FAIL-FAST] Aborted in Stage 3 ({dt:.2f}s)")
                            return 1

    # ── Stage 4: Isolated Stateful Mutators & Rust Tests ─────────
    stage4_jobs: list[tuple[str, list[str], bool]] = []
    for rd in plan.rust_domains:
        if rd in RUST_MODULE_TESTS:
            cmd = list(RUST_MODULE_TESTS[rd])
            if rd == "rust-core" and native_fresh(core_only=True):
                stage4_jobs.append((f"cargo test {rd} (cached)", cmd, False))
            else:
                stage4_jobs.append((f"cargo test {rd}", cmd, False))
    if plan.include_tools:
        for mutator in _stateful_mutator_targets():
            cmd = [
                sys.executable,
                "-m",
                "pytest",
                mutator,
                "-q",
                "--no-header",
                "-p",
                "no:cacheprovider",
            ]
            if fail_fast:
                cmd.append("-x")
            stage4_jobs.append((f"pytest {Path(mutator).stem} (serial)", cmd, True))

    if stage4_jobs:
        print("\n-- Stage 4: Rust Tests & Serial Stateful Mutators --")
        for label, cmd, is_py in stage4_jobs:
            res = _run_step(label, cmd, is_pytest=is_py)
            if not _print_result(res):
                overall_ok = False
                if fail_fast:
                    dt = time.perf_counter() - start_total
                    print(f"\n[FAIL-FAST] Aborted in Stage 4 ({dt:.2f}s)")
                    return 1

    if plan.safety_escalated:
        print(
            "\n[SAFETY GATE] Verified complete strategy/risk/execution + vayren-core safety checks."
        )

    total_s = time.perf_counter() - start_total
    print(f"\n{'=' * 60}")
    if overall_ok:
        print(f"[OK] Module check PASSED in {total_s:.2f}s")
        return 0
    print(f"[FAIL] Module check FAILED in {total_s:.2f}s")
    return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Module-level check (Level 2 of 3-level testing workflow)"
    )
    parser.add_argument(
        "--modules", "-m", nargs="*", help="Modules/crates to check (e.g. broker execution)"
    )
    parser.add_argument("--files", nargs="*", default=None, help="Explicit changed files")
    parser.add_argument("--staged", action="store_true", help="Inspect staged changes only")
    parser.add_argument("--base", default=None, help="Compare commits against base branch/commit")
    parser.add_argument(
        "--all-python", action="store_true", help="Check all Python modules + tools"
    )
    parser.add_argument(
        "--fail-fast", "-x", action="store_true", help="Abort on first failing stage"
    )
    parser.add_argument(
        "--no-parallel", action="store_true", help="Run checks serially (debug mode)"
    )
    parser.add_argument(
        "--include-scope-stats",
        action="store_true",
        help="Include validate_scope.py --stats inside Stage 2 validators",
    )
    parser.add_argument("--plan", action="store_true", help="Print resolved module plan only")
    args = parser.parse_args(argv)

    plan, changed = resolve_plan(
        modules=args.modules,
        files=args.files,
        staged=args.staged,
        base=args.base,
        all_python=args.all_python,
    )
    if plan is None:
        print("[OK] No changed files detected. Nothing to validate.")
        return 0

    if args.plan:
        print(f"# changed files: {len(changed)}")
        print(f"# domains: {list(plan.domains)}")
        print(f"# rust_domains: {list(plan.rust_domains)}")
        print(f"# include_tools: {plan.include_tools}")
        print(f"# safety_escalated: {plan.safety_escalated}")
        print(f"# pyright: {'full' if plan.full_pyright else list(plan.pyright_dirs)}")
        return 0

    return run_module_check(
        plan,
        fail_fast=args.fail_fast,
        parallel=not args.no_parallel,
        include_scope_stats=args.include_scope_stats,
    )


if __name__ == "__main__":
    raise SystemExit(main())
