"""Pre-merge and pre-deploy full gate guard (Level 3 verification stamp).

Records an exact tree fingerprint whenever the full Level 3 ``make check``
gate completes green, stored worktree-locally via ``git rev-parse --git-path``
so concurrent worktrees never collide and the repository working tree stays clean.

Enforces that neither GitHub merges / releases (``tools/release.py``) nor EC2
production deployments proceed on an unverified, stale, or dirty-since-check
tree.

Usage::

    python tools/gate_guard.py --record [--duration 120.5]
    python tools/gate_guard.py --verify --target merge
    python tools/gate_guard.py --verify --target deploy --require-clean
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import subprocess
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STAMP_FILENAME = "vayren_gate_stamp.json"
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


def _stamp_path(root: Path = ROOT) -> Path:
    """Resolve worktree-isolated stamp path (separate per git worktree)."""
    proc = subprocess.run(
        ["git", "rev-parse", "--git-path", STAMP_FILENAME],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode == 0 and proc.stdout.strip():
        candidate = Path(proc.stdout.strip())
        return candidate if candidate.is_absolute() else (root / candidate).resolve()
    return (root / ".git" / STAMP_FILENAME).resolve()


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
    steps: list[str] | None = None,
    root: Path = ROOT,
    stamp_path: Path | None = None,
) -> Path:
    """Persist a verified Level 3 full-gate stamp for the current worktree state."""
    fp, head, branch, dirty = tree_fingerprint(root)
    target = stamp_path or _stamp_path(root)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema_version": 1,
        "gate": "level-3-make-check",
        "fingerprint": fp,
        "head": head,
        "branch": branch,
        "dirty_entries_at_pass": dirty,
        "clean_at_pass": len(dirty) == 0,
        "duration_s": round(float(duration_s), 2),
        "steps": steps or [],
        "recorded_at": datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds"),
    }
    target.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Level 3 gate verification & stamp guard")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--record", action="store_true", help="Record current green Level 3 stamp")
    mode.add_argument("--verify", action="store_true", help="Verify current green Level 3 stamp")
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

    if args.record:
        path = record_gate(duration_s=args.duration)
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
