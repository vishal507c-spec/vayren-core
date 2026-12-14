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
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import ast_cache  # noqa: E402
import validate_authority  # noqa: E402
import validate_imports  # noqa: E402
import validate_language_ownership  # noqa: E402
import validate_routes  # noqa: E402
import validate_structure  # noqa: E402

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


def _run_shared_batch(
    names: list[str],
    cache: ast_cache.AstCache,
    *,
    fail_fast: bool = False,
    files: list[str] | None = None,
) -> list[ValidatorResult]:
    """Execute AST/scan-sharing validators cleanly on one GIL-free worker sequence."""
    out: list[ValidatorResult] = []
    for name in names:
        t0 = time.perf_counter()
        if name == "structure":
            rc, output = validate_structure.run()
        elif name == "imports":
            import_argv = ["--files", *files] if files is not None else []
            rc, output = validate_imports.run(import_argv, cache=cache)
        elif name == "ownership":
            rc, output = validate_language_ownership.run(cache=cache, files=files)
        elif name == "authority":
            rc, output = validate_authority.run([], cache=cache)
        elif name == "routes":
            rc, output = validate_routes.run([], cache=cache)
        else:
            continue
        res = ValidatorResult(
            name=name,
            returncode=rc,
            elapsed_s=time.perf_counter() - t0,
            output=output.strip(),
        )
        out.append(res)
        if fail_fast and rc != 0:
            break
    return out


def _run_one(
    name: str,
    args: tuple[str, ...],
    *,
    env: dict[str, str] | None = None,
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


_SHARED_GROUP_ORDER = ("structure", "ownership", "authority", "imports")
_FAST_SHARED_ORDER = ("structure", "ownership", "imports")


def _run_one_batch(name: str, args: tuple[str, ...]) -> list[ValidatorResult]:
    return [_run_one(name, args)]


def run_all(
    *,
    skip_graph: bool = False,
    include_scope_stats: bool = False,
    fast_only: bool = False,
    fail_fast: bool = False,
    workers: int | None = None,
    cache: ast_cache.AstCache | None = None,
    files: list[str] | None = None,
) -> tuple[bool, list[ValidatorResult]]:
    """Run validators in parallel; share one live AstCache across AST validators."""
    shared_cache = cache if cache is not None else ast_cache.AstCache()
    if fast_only:
        with ThreadPoolExecutor(max_workers=2) as pool:
            arch_fut = pool.submit(
                _run_one_batch, "architecture", ("tools/validate_architecture_gate.py",)
            )
            ast_fut = pool.submit(
                _run_shared_batch,
                list(_FAST_SHARED_ORDER),
                shared_cache,
                fail_fast=fail_fast,
                files=files,
            )
            fast_results: list[ValidatorResult] = []
            for fut in (ast_fut, arch_fut):
                fast_results.extend(fut.result())
            fast_ok = all(r.returncode == 0 for r in fast_results)
            return fast_ok, sorted(fast_results, key=lambda r: r.name)
    specs: list[tuple[str, tuple[str, ...]]] = [
        (name, cmd) for name, cmd in VALIDATOR_COMMANDS if not (skip_graph and name == "repo_graph")
    ]
    if include_scope_stats:
        specs.append(("scope_stats", ("tools/validate_scope.py", "--stats")))

    shared_set = set(_SHARED_GROUP_ORDER)
    in_proc_names = [name for name in _SHARED_GROUP_ORDER if any(s[0] == name for s in specs)]
    has_routes = any(s[0] == "routes" for s in specs)
    sub_specs = [(name, cmd) for name, cmd in specs if name not in shared_set and name != "routes"]

    max_workers = max(
        1, workers or min(len(sub_specs) + (2 if has_routes else 1), (os.cpu_count() or 4))
    )
    results: list[ValidatorResult] = []
    ok = True

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        pending: set[Future[list[ValidatorResult]]] = {
            pool.submit(_run_one_batch, name, cmd) for name, cmd in sub_specs
        }
        if in_proc_names:
            pending.add(
                pool.submit(_run_shared_batch, in_proc_names, shared_cache, fail_fast=fail_fast)
            )
        if has_routes:
            pending.add(
                pool.submit(_run_shared_batch, ["routes"], shared_cache, fail_fast=fail_fast)
            )
        while pending:
            done, pending = wait(pending, return_when=FIRST_COMPLETED)
            for fut in done:
                for res in fut.result():
                    results.append(res)
                    if res.returncode != 0:
                        ok = False
                if not ok and fail_fast:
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
        "--fast",
        action="store_true",
        help="Run fast in-process governance subset (structure, ownership, imports, architecture).",
    )
    parser.add_argument(
        "--files",
        nargs="*",
        default=None,
        help="Scope --fast ownership/import checks to explicit files (O(changed) at 10M LOC).",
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
        fast_only=args.fast,
        fail_fast=args.fail_fast,
        workers=args.workers or None,
        files=args.files,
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
