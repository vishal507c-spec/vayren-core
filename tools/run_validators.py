"""Parallel failure-first validator orchestrator for VAYREN.

Runs all repository static/governance validators concurrently without weakening
any check. Each validator keeps its standalone CLI untouched while this runner
eliminates serial subprocess wall-time across CPU cores and fails fast on the
first violation.

Usage::

    python tools/run_validators.py
    python tools/run_validators.py --fail-fast
    python tools/run_validators.py --include-scope-stats
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# All checks are strictly read-only against repository state (no writes).
VALIDATOR_COMMANDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("structure", ("tools/validate_structure.py",)),
    ("imports", ("tools/validate_imports.py",)),
    ("ownership", ("tools/validate_language_ownership.py",)),
    ("architecture", ("tools/validate_architecture_gate.py",)),
    ("authority", ("tools/validate_authority.py",)),
    ("routes", ("tools/validate_routes.py",)),
    ("repo_graph", ("tools/validate_repo_graph.py",)),
    ("context", ("tools/context_engine.py", "--check")),
)


@dataclass(frozen=True)
class ValidatorResult:
    """Measured outcome of one validator execution."""

    name: str
    returncode: int
    elapsed_s: float
    output: str


def _run_one(
    name: str, args: tuple[str, ...], *, env: dict[str, str] | None = None
) -> ValidatorResult:
    """Execute one validator script and capture merged stdout/stderr."""
    t0 = time.perf_counter()
    proc = subprocess.run(
        [sys.executable, *args],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    elapsed = time.perf_counter() - t0
    merged = (proc.stdout or "") + (("\n" + proc.stderr) if proc.stderr else "")
    return ValidatorResult(
        name=name,
        returncode=proc.returncode,
        elapsed_s=elapsed,
        output=merged.strip(),
    )


def run_all(
    *,
    skip_graph: bool = False,
    include_scope_stats: bool = False,
    fail_fast: bool = False,
    workers: int | None = None,
) -> tuple[bool, list[ValidatorResult]]:
    """Run validators in parallel; return `(all_passed, ordered_results)`."""
    specs: list[tuple[str, tuple[str, ...]]] = [
        (name, cmd) for name, cmd in VALIDATOR_COMMANDS if not (skip_graph and name == "repo_graph")
    ]
    if include_scope_stats:
        specs.append(("scope_stats", ("tools/validate_scope.py", "--stats")))

    max_workers = max(1, workers or min(len(specs), (os.cpu_count() or 4)))
    results: list[ValidatorResult] = []
    ok = True

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        future_map = {pool.submit(_run_one, name, cmd): name for name, cmd in specs}
        pending = set(future_map.keys())
        while pending:
            done, pending = wait(pending, return_when=FIRST_COMPLETED)
            for fut in done:
                res = fut.result()
                results.append(res)
                if res.returncode != 0:
                    ok = False
                    if fail_fast:
                        for rem in pending:
                            rem.cancel()
                        return False, sorted(results, key=lambda r: r.name)
    return ok, sorted(results, key=lambda r: r.name)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run VAYREN validators in parallel.")
    parser.add_argument(
        "--skip-graph",
        action="store_true",
        help="Skip stale-graph hash check during fast mid-edit checks (explicit opt-in).",
    )
    parser.add_argument(
        "--include-scope-stats",
        action="store_true",
        help="Also run tools/validate_scope.py --stats (matches CI validators job).",
    )
    parser.add_argument(
        "--fail-fast",
        action="store_true",
        help="Stop early and surface the first validator failure.",
    )
    parser.add_argument("--workers", type=int, default=0, help="Override thread pool size.")
    args = parser.parse_args(argv)

    t0 = time.perf_counter()
    ok, results = run_all(
        skip_graph=args.skip_graph,
        include_scope_stats=args.include_scope_stats,
        fail_fast=args.fail_fast,
        workers=args.workers or None,
    )
    wall = time.perf_counter() - t0

    for res in results:
        status = "PASS" if res.returncode == 0 else f"FAIL(rc={res.returncode})"
        print(f"  [{status}] {res.name:<14} {res.elapsed_s:.2f}s")
        if res.returncode != 0 and res.output:
            print(res.output)

    mode = "fail-fast" if args.fail_fast else "full"
    verdict = "PASS" if ok else "FAIL"
    print(f"Validators ({mode}): {verdict} ({len(results)} checks in {wall:.2f}s wall)")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
