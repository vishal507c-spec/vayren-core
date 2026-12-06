"""Pre-merge and pre-deploy full gate guard (Level 3 verification stamp).

Records an exact tree fingerprint whenever the full Level 3 ``make check``
gate completes green, stored worktree-locally via ``git rev-parse --git-path``
so concurrent worktrees never collide and the repository working tree stays clean.

Enforces that neither GitHub merges / releases (``tools/release.py``) nor EC2
production deployments proceed on an unverified, stale, or dirty-since-check
tree.

Usage::

    python tools/gate_guard.py --run-check   (used by `make check`: records
                                              PASS/FAIL/INTERRUPTED attempts)
    python tools/gate_guard.py --record [--duration 120.5]
    python tools/gate_guard.py --verify --target merge
    python tools/gate_guard.py --verify --target deploy --require-clean
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STAMP_FILENAME = "vayren_gate_stamp.json"
START_FILENAME = "vayren_gate_start.json"
TIMINGS_FILENAME = "vayren_gate_timings.jsonl"
DEFAULT_MAX_AGE_HOURS = 24.0

# Runtime/generated paths excluded from dirty-tree invalidation (never product/test code).
IGNORED_RUNTIME_PREFIXES = (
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


@dataclass(frozen=True)
class GateStatus:
    """Verification result for the current worktree state."""

    ok: bool
    reason: str
    fingerprint: str
    head: str
    branch: str
    recorded_at: str | None = None
    stamp_path: str = ""


def _git(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def _git_path_file(filename: str, root: Path = ROOT) -> Path:
    """Resolve one worktree-local git-path file (separate per git worktree)."""
    proc = subprocess.run(
        ["git", "rev-parse", "--git-path", filename],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode == 0 and proc.stdout.strip():
        candidate = Path(proc.stdout.strip())
        return candidate if candidate.is_absolute() else (root / candidate).resolve()
    return (root / ".git" / filename).resolve()


def _stamp_path(root: Path = ROOT) -> Path:
    """Resolve worktree-isolated stamp path (separate per git worktree)."""
    return _git_path_file(STAMP_FILENAME, root)


def mark_gate_start(root: Path = ROOT) -> Path:
    """Record the gate start instant (wall + monotonic) for duration timing."""
    target = _git_path_file(START_FILENAME, root)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(
            {
                "monotonic": time.monotonic(),
                "wall": datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds"),
            }
        )
        + "\n",
        encoding="utf-8",
    )
    return target


def _read_gate_start(root: Path = ROOT) -> float | None:
    try:
        data = json.loads(_git_path_file(START_FILENAME, root).read_text(encoding="utf-8"))
        value = float(data["monotonic"])
        return value
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _append_timing(
    *,
    root: Path,
    fingerprint: str,
    head: str,
    branch: str,
    duration_s: float,
    status: str,
    run_id: str | None = None,
    failed_stage: str | None = None,
    exit_code: int | None = None,
    log_path: str | None = None,
) -> Path:
    """Append one attempt record (history across gate runs; statuses kept apart)."""
    target = _git_path_file(TIMINGS_FILENAME, root)
    target.parent.mkdir(parents=True, exist_ok=True)
    record: dict[str, object] = {
        "recorded_at": datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds"),
        "duration_s": round(float(duration_s), 2),
        "status": status,
        "head": head,
        "branch": branch,
        "fingerprint": fingerprint,
    }
    if run_id is not None:
        record["run_id"] = run_id
    if failed_stage is not None:
        record["failed_stage"] = failed_stage
    if exit_code is not None:
        record["exit_code"] = exit_code
    if log_path is not None:
        record["log_path"] = log_path
    with target.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record) + "\n")
    return target


def _sweep_incomplete_starts(root: Path, *, exclude: Path | None = None) -> list[str]:
    """Record orphaned START markers from hard-killed runs as incomplete.

    A start file that survived its run (power loss / SIGKILL) can never be
    completed retroactively; the next invocation recognises it, appends an
    ``incomplete`` attempt and removes it. Concurrent live runs keep their
    own per-run files, so only files that are not the current run are swept.
    """
    swept: list[str] = []
    git_dir = _git_path_file(START_FILENAME, root).parent
    candidates = sorted(git_dir.glob("vayren_gate_start*.json"))
    for path in candidates:
        if exclude is not None and path.resolve() == exclude.resolve():
            continue
        run_id = path.stem.removeprefix("vayren_gate_start_") or "legacy"
        duration_s = 0.0
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            wall = datetime.datetime.fromisoformat(str(data["wall"]))
            duration_s = max(
                0.0,
                (datetime.datetime.now(datetime.UTC) - wall).total_seconds(),
            )
        except (OSError, ValueError, KeyError):
            duration_s = 0.0
        fp, head, branch, _dirty = tree_fingerprint(root)
        _append_timing(
            root=root,
            fingerprint=fp,
            head=head,
            branch=branch,
            duration_s=duration_s,
            status="incomplete",
            run_id=run_id,
        )
        path.unlink(missing_ok=True)
        swept.append(run_id)
    return swept


def is_runtime_noise(relpath: str) -> bool:
    """True for runtime/cache/log files that should never invalidate a code check."""
    posix = relpath.replace("\\", "/").lstrip("./")
    if posix.startswith(IGNORED_RUNTIME_PREFIXES):
        return True
    return posix.endswith((".log", ".tmp", ".sqlite", ".db"))


def _filtered_status_lines(root: Path = ROOT) -> list[str]:
    proc = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc.returncode != 0:
        return []
    lines: list[str] = []
    for raw in proc.stdout.splitlines():
        if len(raw) < 4:
            continue
        path = raw[3:].strip().strip('"')
        if " -> " in path:
            path = path.split(" -> ")[-1].strip()
        if path and not is_runtime_noise(path):
            lines.append(f"{raw[:2]} {path}")
    return sorted(lines)


def tree_fingerprint(root: Path = ROOT) -> tuple[str, str, str, list[str]]:
    """Compute `(sha256_fingerprint, head_sha, branch, dirty_entries)` for worktree."""
    head_proc = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True, check=False
    )
    head = head_proc.stdout.strip() if head_proc.returncode == 0 else "NO_HEAD"

    branch_proc = subprocess.run(
        ["git", "branch", "--show-current"], cwd=root, capture_output=True, text=True, check=False
    )
    branch = branch_proc.stdout.strip() if branch_proc.returncode == 0 else ""

    dirty = _filtered_status_lines(root)
    hasher = hashlib.sha256()
    hasher.update(f"head={head}\n".encode())
    for line in dirty:
        hasher.update(f"{line}\n".encode())
        rel = line[3:]
        target = root / rel
        if target.is_file():
            try:
                data = target.read_bytes()
            except OSError:
                data = b"<unreadable>"
            hasher.update(hashlib.sha256(data).hexdigest().encode())
            hasher.update(b"\n")
        else:
            hasher.update(b"<missing-or-dir>\n")
    return hasher.hexdigest(), head, branch, dirty


def record_gate(
    *,
    duration_s: float = 0.0,
    started_monotonic: float | None = None,
    steps: list[str] | None = None,
    root: Path = ROOT,
    stamp_path: Path | None = None,
    run_id: str | None = None,
    log_path: str | None = None,
) -> Path:
    """Persist a verified Level 3 full-gate stamp for the current worktree state."""
    fp, head, branch, dirty = tree_fingerprint(root)
    target = stamp_path or _stamp_path(root)
    target.parent.mkdir(parents=True, exist_ok=True)
    measured = (
        max(0.0, time.monotonic() - started_monotonic)
        if started_monotonic is not None
        else float(duration_s)
    )
    payload = {
        "schema_version": 1,
        "gate": "level-3-make-check",
        "fingerprint": fp,
        "head": head,
        "branch": branch,
        "dirty_entries_at_pass": dirty,
        "clean_at_pass": len(dirty) == 0,
        "duration_s": round(measured, 2),
        "steps": steps or [],
        "recorded_at": datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds"),
    }
    target.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    _append_timing(
        root=root,
        fingerprint=fp,
        head=head,
        branch=branch,
        duration_s=measured,
        status="pass",
        run_id=run_id,
        log_path=log_path,
    )
    return target


def verify_gate(
    *,
    target: str = "merge",
    require_clean: bool = False,
    max_age_hours: float = DEFAULT_MAX_AGE_HOURS,
    root: Path = ROOT,
    stamp_path: Path | None = None,
) -> GateStatus:
    """Verify the current worktree matches a fresh green Level 3 ``make check``."""
    fp, head, branch, dirty = tree_fingerprint(root)
    resolved_stamp = stamp_path or _stamp_path(root)
    if require_clean and dirty:
        sample = ", ".join(dirty[:5])
        return GateStatus(
            ok=False,
            reason=(
                f"Blocked {target}: working tree has {len(dirty)} uncommitted change(s) "
                f"({sample}). Commit cleanly and re-run `make check` first."
            ),
            fingerprint=fp,
            head=head,
            branch=branch,
            stamp_path=str(resolved_stamp),
        )
    if not resolved_stamp.is_file():
        return GateStatus(
            ok=False,
            reason=(
                f"Blocked {target}: no Level 3 `make check` stamp found at {resolved_stamp}. "
                f"Run full `make check` first."
            ),
            fingerprint=fp,
            head=head,
            branch=branch,
            stamp_path=str(resolved_stamp),
        )
    try:
        data = json.loads(resolved_stamp.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return GateStatus(
            ok=False,
            reason=f"Blocked {target}: corrupt gate stamp ({exc}). Re-run `make check`.",
            fingerprint=fp,
            head=head,
            branch=branch,
            stamp_path=str(resolved_stamp),
        )

    recorded_fp = str(data.get("fingerprint", ""))
    recorded_at = str(data.get("recorded_at", ""))
    if recorded_fp != fp:
        return GateStatus(
            ok=False,
            reason=(
                f"Blocked {target}: tree changed since last green `make check` "
                f"(recorded_head={data.get('head', '?')[:8]}, recorded_at={recorded_at or '?'}). "
                f"Re-run full `make check` before {target}."
            ),
            fingerprint=fp,
            head=head,
            branch=branch,
            recorded_at=recorded_at,
            stamp_path=str(resolved_stamp),
        )

    if max_age_hours > 0 and recorded_at:
        try:
            ts = datetime.datetime.fromisoformat(recorded_at)
            age_h = (datetime.datetime.now(datetime.UTC) - ts).total_seconds() / 3600.0
            if age_h > max_age_hours:
                return GateStatus(
                    ok=False,
                    reason=(
                        f"Blocked {target}: last green `make check` is {age_h:.1f}h old "
                        f"(limit {max_age_hours:.1f}h). Re-run `make check`."
                    ),
                    fingerprint=fp,
                    head=head,
                    branch=branch,
                    recorded_at=recorded_at,
                    stamp_path=str(resolved_stamp),
                )
        except ValueError:
            return GateStatus(
                ok=False,
                reason=f"Blocked {target}: unreadable stamp timestamp {recorded_at!r}.",
                fingerprint=fp,
                head=head,
                branch=branch,
                recorded_at=recorded_at,
                stamp_path=str(resolved_stamp),
            )

    return GateStatus(
        ok=True,
        reason=(
            f"GREEN gate verified for {target} (branch={branch or '?'} "
            f"head={head[:8]} recorded_at={recorded_at})"
        ),
        fingerprint=fp,
        head=head,
        branch=branch,
        recorded_at=recorded_at,
        stamp_path=str(resolved_stamp),
    )


# Stage order mirrors `make check` (cheap deterministic checks first, pytest
# last). Each stage is a make target so the target recipes stay the single
# definition of the commands themselves.
CHECK_STAGES: tuple[str, ...] = (
    "validate-repo-graph",
    "lint",
    "typecheck",
    "validate-structure",
    "validate-imports",
    "validate-language",
    "validate-architecture",
    "validate-authority",
    "validate-routes",
    "validate-scope",
    "context-check",
    "rust",
    "test",
)


def _make_executable() -> str | None:
    return os.environ.get("MAKE") or shutil.which("make")


def run_check(
    stages: list[tuple[str, list[str]]] | None = None,
    *,
    root: Path = ROOT,
) -> int:
    """Run every gate stage, recording PASS/FAIL/INTERRUPTED attempts.

    The green stamp is written only when every stage passes. A failed stage
    stops the run and returns that stage's exit code; Ctrl+C terminates the
    child, records ``interrupted`` and returns 130. Orphaned START markers
    from hard-killed runs are swept as ``incomplete`` at entry. Concurrent
    runs use unique run ids/start files, so attempts never overwrite each
    other. Stage output streams to the terminal and to a per-run log file.
    """
    run_id = uuid.uuid4().hex[:12]
    started = time.monotonic()
    git_dir = _git_path_file(START_FILENAME, root).parent
    start_path = git_dir / f"vayren_gate_start_{run_id}.json"
    log_path = git_dir / f"vayren_gate_{run_id}.log"
    _sweep_incomplete_starts(root, exclude=start_path)
    git_dir.mkdir(parents=True, exist_ok=True)
    start_path.write_text(
        json.dumps(
            {
                "run_id": run_id,
                "monotonic": started,
                "wall": datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds"),
            }
        )
        + "\n",
        encoding="utf-8",
    )
    fp, head, branch, _dirty = tree_fingerprint(root)
    if stages is None:
        make_exe = _make_executable()
        if make_exe is None:
            _append_timing(
                root=root,
                fingerprint=fp,
                head=head,
                branch=branch,
                duration_s=time.monotonic() - started,
                status="fail",
                run_id=run_id,
                failed_stage="runner",
                exit_code=2,
                log_path=str(log_path),
            )
            start_path.unlink(missing_ok=True)
            print("GATE FAIL: `make` not found on PATH (set MAKE)", flush=True)
            return 2
        stages = [(target, [make_exe, target]) for target in CHECK_STAGES]

    failed_stage: str | None = None
    current_stage = ""
    failed_rc = 0
    interrupted = False
    with log_path.open("w", encoding="utf-8") as log:
        for name, argv in stages:
            current_stage = name
            header = f"\n=== GATE STAGE {name}: {' '.join(argv)} ===\n"
            sys.stdout.write(header)
            log.write(header)
            log.flush()
            stage_start = time.monotonic()
            proc: subprocess.Popen[str] | None = None
            try:
                proc = subprocess.Popen(
                    argv,
                    cwd=root,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    bufsize=1,
                )
                assert proc.stdout is not None
                for line in proc.stdout:
                    sys.stdout.write(line)
                    log.write(line)
                rc = proc.wait()
            except KeyboardInterrupt:
                interrupted = True
                if proc is not None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait()
                break
            elapsed = time.monotonic() - stage_start
            log.write(f"=== STAGE {name} rc={rc} in {elapsed:.1f}s ===\n")
            log.flush()
            print(f"[gate] {name}: rc={rc} in {elapsed:.1f}s", flush=True)
            if rc != 0:
                failed_stage = name
                failed_rc = rc
                break

    duration = time.monotonic() - started
    start_path.unlink(missing_ok=True)
    if interrupted:
        _append_timing(
            root=root,
            fingerprint=fp,
            head=head,
            branch=branch,
            duration_s=duration,
            status="interrupted",
            run_id=run_id,
            failed_stage=current_stage,
            exit_code=130,
            log_path=str(log_path),
        )
        print(f"GATE INTERRUPTED during {current_stage} (recorded, run {run_id})", flush=True)
        return 130
    if failed_stage is not None:
        _append_timing(
            root=root,
            fingerprint=fp,
            head=head,
            branch=branch,
            duration_s=duration,
            status="fail",
            run_id=run_id,
            failed_stage=failed_stage,
            exit_code=failed_rc,
            log_path=str(log_path),
        )
        print(f"GATE FAIL at {failed_stage}: rc={failed_rc} (recorded, run {run_id})", flush=True)
        return failed_rc
    record_gate(
        started_monotonic=started,
        steps=[name for name, _argv in stages],
        root=root,
        run_id=run_id,
        log_path=str(log_path),
    )
    print(f"GATE PASS in {duration:.1f}s (run {run_id})", flush=True)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Level 3 gate verification & stamp guard")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--record", action="store_true", help="Record current green Level 3 stamp")
    mode.add_argument("--verify", action="store_true", help="Verify current green Level 3 stamp")
    mode.add_argument(
        "--mark-start", action="store_true", help="Record gate start instant for duration timing"
    )
    mode.add_argument(
        "--run-check",
        action="store_true",
        help="Run all gate stages, recording PASS/FAIL/INTERRUPTED attempts",
    )
    parser.add_argument("--duration", type=float, default=0.0, help="Measured gate duration (s)")
    parser.add_argument(
        "--target",
        choices=("merge", "deploy", "release"),
        default="merge",
        help="Protected action name for diagnostics",
    )
    parser.add_argument("--require-clean", action="store_true", help="Fail if tree is dirty")
    parser.add_argument(
        "--max-age-hours",
        type=float,
        default=DEFAULT_MAX_AGE_HOURS,
        help="Max stamp age before re-verification is required",
    )
    args = parser.parse_args(argv)

    if args.run_check:
        return run_check()

    if args.mark_start:
        print(f"GATE START MARKED: {mark_gate_start()}")
        return 0

    if args.record:
        path = record_gate(
            duration_s=args.duration,
            started_monotonic=_read_gate_start(),
        )
        print(f"GATE STAMP RECORDED: {path}")
        return 0

    status = verify_gate(
        target=args.target,
        require_clean=args.require_clean,
        max_age_hours=args.max_age_hours,
    )
    print(status.reason)
    return 0 if status.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
