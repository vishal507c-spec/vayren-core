"""Suite-partitioned pytest driver.

Each entry runs in its OWN fresh interpreter for suite isolation: every
interpreter starts clean and exits before the next one begins.

Stdlib only. Exit code 0 iff every partition passed.

`--safe-parallel` (opt-in, used by the local `make test`): two measured
groups additionally run through pytest-xdist with a bounded 2 workers and
`--dist loadfile` (whole files stay on one worker):
* the `src/execution/tests` + `src/broker/tests` partitions, and
* an explicit allowlist of read-only `tools/tests` files.
Everything else - including every unclassified/new test file - runs
serially, and the stateful live-tree mutator suites are never parallelised.
Measured on this machine (2026-12-05): execution+broker 182.4s -> 104.1s
and the pure tools group 139.1s -> 79.9s, with junit outcomes byte-identical
to the serial runs (743 and 313 testcases, same pass/skip reasons).
Without the flag the behaviour is exactly the historical serial runner.
After any build in this invocation, freshness is re-verified before a
single test launches: inputs changed during compilation stop the run
instead of testing a stale artifact.

`--skip-build` skips the unconditional `build_rust.py` re-run when the
native artifacts are provably fresh (all 7 release cdylibs + the shell
binary exist and are newer than every Rust source). The check is
fail-closed: anything missing, older, or unreadable triggers the build.
This removes the duplicate full-chain invocation when the caller (e.g. CI
`build-test`, which runs `build_rust.py --test` first) already built.
`--lean` uses the lean artifact set instead (kernel cdylib + shell
binary, mirroring `build_rust.py --lean-build`) in both the gate and the
fallback build (build only - no workspace test re-run), so the six view
release DLLs are never required here. The timestamp freshness gate behind
`--skip-build` is only for callers that built in the same job (CI); the
local `make test` deliberately does NOT skip, so cargo's own fingerprint
(flags/features/toolchain included) decides whether anything rebuilds.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Partitions with live test files only (2026-09-21 cleanup): every entry
# must exist AND collect tests, otherwise the partition runner fails the
# gate. Empty/missing tests/ dirs stay covered by
# scripts/tests/test_gate_coverage.py only when they gain test files.
PARTS = (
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
)

# Partitions proven xdist-safe at loadfile (app runs serially for daemon/latency
# isolation; everything not listed here stays serial).
SAFE_PARALLEL_PARTS = (
    "src/strategy/tests",
    "src/execution/tests",
    "src/broker/tests",
)

# Latency-asserting app suites stay serial with clean CPU; remaining app tests run parallel.
APP_LATENCY_FILES = (
    "src/app/tests/test_historical_download_service.py",
    "src/app/tests/test_live_dashboard_verification.py",
    "src/app/tests/test_startup_nonblocking.py",
    "src/app/tests/test_system_download_live_reliability_e2e.py",
)

# Timing/wall-latency remote regression stays serial with clean CPU; others run parallel.
REMOTE_LATENCY_FILES = ("src/remote/tests/test_snapshot_wedge_repro.py",)

# Read-only tools suites proven xdist-safe at 2 workers / loadfile (identical
# junit outcomes vs serial, 2026-12-05). Mirrors the CI test-shard-pure file
# list. The two live-tree mutators (test_validate_scope, test_failure_intel)
# and every other tools/tests file always run in the serial complement step,
# so unclassified/new files default to the safe serial group.
PURE_TOOLS_FILES = (
    "tools/tests/test_ai_memory_budget.py",
    "tools/tests/test_authority.py",
    "tools/tests/test_build_rust.py",
    "tools/tests/test_context.py",
    "tools/tests/test_context_packet.py",
    "tools/tests/test_execute_surface.py",
    "tools/tests/test_gate_coverage.py",
    "tools/tests/test_gate_workflow.py",
    "tools/tests/test_language_governance.py",
    "tools/tests/test_patch_surface.py",
    "tools/tests/test_repo_graph.py",
    "tools/tests/test_repo_index.py",
    "tools/tests/test_router.py",
    "tools/tests/test_run_tests.py",
    "tools/tests/test_shard_contract.py",
)

SAFE_PARALLEL_WORKERS = min(6, max(2, (os.cpu_count() or 4) // 2))


def _available_ram_gb() -> float | None:
    """Return currently available system RAM in GiB using stdlib only, or None."""
    if sys.platform == "win32":
        try:
            import ctypes

            class _MemStatus(ctypes.Structure):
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

            stat = _MemStatus()
            stat.dwLength = ctypes.sizeof(_MemStatus)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
                return float(stat.ullAvailPhys) / (1024.0**3)
        except Exception:
            return None
    elif Path("/proc/meminfo").is_file():
        try:
            for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
                if line.startswith("MemAvailable:"):
                    kb = float(line.split()[1])
                    return kb / (1024.0**2)
        except (OSError, ValueError, IndexError):
            return None
    return None


def _hardware_worker_budget() -> int:
    """Total concurrent pytest worker budget across all partitions in a wave.

    Prevents oversubscription (e.g. 4 xdist partitions x 6 workers = 24
    processes on a 12-core laptop), leaving headroom for OS & loopback sockets.
    """
    cpus = os.cpu_count() or 4
    cpu_budget = max(2, min(8, cpus - 2 if cpus >= 4 else cpus))
    avail_gb = _available_ram_gb()
    if avail_gb is None:
        return cpu_budget
    ram_budget = max(2, int(avail_gb // 0.9))
    return max(2, min(cpu_budget, ram_budget))


def _rebalance_wave_workers(
    wave: list[tuple[str, list[str], list[str]]], *, budget: int
) -> list[tuple[str, list[str], list[str]]]:
    """Scale each xdist step's ``-n`` so concurrent wave workers stay within ``budget``."""
    wave_conc = min(4, len(wave))
    xdist_steps = sum(1 for _, _, extra in wave if "-n" in extra)
    if xdist_steps == 0:
        return wave
    serial_conc = min(len(wave) - xdist_steps, max(0, wave_conc - xdist_steps))
    active_xdist = min(xdist_steps, max(1, wave_conc - serial_conc))
    avail_for_xdist = max(active_xdist, budget - serial_conc)
    per_part = max(1, min(SAFE_PARALLEL_WORKERS, avail_for_xdist // active_xdist))
    balanced: list[tuple[str, list[str], list[str]]] = []
    for label, paths, extra in wave:
        if "-n" in extra:
            idx = extra.index("-n")
            if per_part == 1:
                # Drop xdist flags completely instead of spawning a 1-worker controller.
                new_extra = [
                    tok
                    for i, tok in enumerate(extra)
                    if i not in (idx, idx + 1)
                    and tok != "--dist"
                    and (i == 0 or extra[i - 1] != "--dist")
                ]
            else:
                new_extra = list(extra)
                new_extra[idx + 1] = str(per_part)
            balanced.append((label, paths, new_extra))
        else:
            balanced.append((label, paths, extra))
    return balanced


def _expected_artifacts(*, lean: bool = False, core_only: bool = False) -> list[Path]:
    """Native artifacts the test path requires.

    Full path: everything build_rust.py guarantees. Lean path (mirrors
    `build_rust.py --lean-test`): only the shipped kernel cdylib + the
    debug shell binary — the six view release DLLs have no consumer here.
    Core-only path: shipped kernel cdylib only.
    """
    system = platform.system().lower()
    ext = "dll" if system.startswith("win") else ("dylib" if system == "darwin" else "so")
    prefix = "" if system.startswith("win") else "lib"
    if core_only:
        return [ROOT / "target" / "release" / f"{prefix}vayren_core.{ext}"]
    libs = (
        "vayren_core",
        "vayren_portfolio_view",
        "vayren_live_view",
        "vayren_system_view",
        "vayren_strategy_lab_view",
        "vayren_research_view",
        "vayren_market_view",
    )
    if lean:
        libs = ("vayren_core",)
    artifacts = [ROOT / "target" / "release" / f"{prefix}{name}.{ext}" for name in libs]
    shell = "vayren-shell.exe" if system.startswith("win") else "vayren-shell"
    artifacts.append(ROOT / "target" / "debug" / shell)
    return artifacts


def _stamp_path(root: Path | None = None) -> Path:
    return (root or ROOT) / "target" / "release" / "vayren_build_stamp.json"


def _input_files(root: Path | None = None) -> dict[str, str]:
    """Per-file content hashes of every artifact-affecting input.

    Keys are repo-relative POSIX paths; values are sha256 of the
    EOL-normalised content (CRLF/CR -> LF, mirroring repo_graph's canonical
    normalisation so Windows and CI checkouts of identical content agree).
    """
    base_root = root or ROOT
    files: list[Path] = []
    crates = base_root / "crates"
    if crates.is_dir():
        files.extend(
            p
            for p in crates.rglob("*")
            if p.is_file()
            and p.suffix in (".rs", ".slint", ".toml", ".lock")
            and "target" not in p.parts
        )
    for extra in (
        base_root / "Cargo.toml",
        base_root / "Cargo.lock",
        base_root / ".cargo" / "config.toml",
    ):
        if extra.is_file():
            files.append(extra)
    manifest: dict[str, str] = {}
    for path in sorted(files, key=lambda p: p.relative_to(base_root).as_posix()):
        data = path.read_bytes().replace(b"\r\n", b"\n").replace(b"\r", b"\n")
        manifest[path.relative_to(base_root).as_posix()] = hashlib.sha256(data).hexdigest()
    return manifest


def _core_input_files(files: dict[str, str]) -> dict[str, str]:
    """Subset of input files that can affect `vayren-core` cdylib compilation."""
    return {
        k: v
        for k, v in files.items()
        if k.startswith(("crates/vayren-core/", ".cargo/")) or "/" not in k
    }


def _aggregate_hash(files: dict[str, str], root: Path | None = None) -> str:
    """Aggregate inputs hash: per-file hashes + toolchain/flag identity."""
    _ = root  # toolchain/flag identity is environment-global, not per-root
    hasher = hashlib.sha256()
    for relpath in sorted(files):
        hasher.update(relpath.encode())
        hasher.update(b"\0")
        hasher.update(bytes.fromhex(files[relpath]))
    # CI jobs that download a pre-built kernel artifact may pass the exact
    # `rustc --version` emitted by build-core to avoid installing rustup on
    # pure Python shards. Locally (env unset) always invoke `rustc --version`.
    rustc_override = os.environ.get("VAYREN_RUSTC_VERSION", "").strip()
    if rustc_override:
        version = rustc_override
    else:
        rustc = shutil.which("rustc")
        version = "unavailable"
        if rustc:
            try:
                version = (
                    subprocess.run(
                        [rustc, "--version"], capture_output=True, text=True, timeout=10
                    ).stdout.strip()
                    or "unavailable"
                )
            except (OSError, subprocess.SubprocessError):
                version = "unavailable"
    hasher.update(f"rustc={version}".encode())
    for key in sorted(os.environ):
        if key == "RUSTFLAGS" or key.startswith("CARGO_PROFILE_"):
            hasher.update(f"{key}={os.environ[key]}".encode())
    return hasher.hexdigest()


def _inputs_hash(root: Path | None = None) -> str:
    """Content hash of every input that can change a Rust artifact."""
    return _aggregate_hash(_input_files(root), root)


def _touch_changed_inputs(files: dict[str, str]) -> list[str]:
    """Bump mtime on inputs whose content differs from the stamped build.

    Cargo's own freshness is mtime-based, so a content edit with a preserved
    timestamp rebuilds nothing - and a stamp written afterwards would then
    falsely verify the stale artifact. Touching exactly the changed files
    before building makes cargo recompile only the affected crates;
    unchanged files keep their mtimes, so a no-change run stays a cargo
    no-op. Stamps written before per-file manifests existed carry no
    ``files`` key: then only files older than the newest artifact (the
    preserved-timestamp shape) are touched, and cargo's own fingerprint
    handles normally-timestamped edits. Returns touched repo-relative paths.
    """
    recorded: dict[str, str] = {}
    have_manifest = False
    try:
        stamp = json.loads(_stamp_path().read_text(encoding="utf-8"))
        recorded = stamp.get("files") or {}
        have_manifest = bool(recorded)
    except (OSError, ValueError):
        recorded = {}
    artifact_mtimes = [p.stat().st_mtime_ns for p in _expected_artifacts() if p.is_file()]
    newest_artifact = max(artifact_mtimes) if artifact_mtimes else None
    touched: list[str] = []
    for relpath, digest in sorted(files.items()):
        if have_manifest:
            if recorded.get(relpath) == digest:
                continue
        elif newest_artifact is None:
            continue
        else:
            # Legacy stamp (pre-manifest): only suspiciously old inputs.
            try:
                if (ROOT / relpath).stat().st_mtime_ns > newest_artifact:
                    continue
            except OSError:
                continue
        try:
            os.utime(ROOT / relpath, None)
            touched.append(relpath)
        except OSError:
            continue
    return touched


def _artifact_sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write_build_stamp(files: dict[str, str] | None = None) -> Path:
    """Record inputs-hash + per-file manifest + artifact hashes after a build.

    ``files`` is the manifest computed BEFORE the build (build_rust passes
    it in): inputs changed during the build therefore keep the old hash in
    the stamp and are caught as changed on the next freshness check, instead
    of being silently blessed. Artifact hashes are read after the build.
    """
    artifacts: dict[str, str] = {}
    for path in _expected_artifacts():
        if path.is_file():
            artifacts[path.name] = _artifact_sha(path)
    manifest = files if files is not None else _input_files()
    core_manifest = _core_input_files(manifest)
    target = _stamp_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(
            {
                "inputs_hash": _aggregate_hash(manifest),
                "core_inputs_hash": _aggregate_hash(core_manifest),
                "files": manifest,
                "artifacts": artifacts,
            },
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )
    return target


def native_fresh(*, lean: bool = False, core_only: bool = False) -> bool:
    """True only when the build stamp proves artifacts match current inputs.

    Fail-closed: a missing/unreadable stamp, an inputs-hash mismatch (source,
    manifest, config, toolchain or flag change - including edits whose
    timestamps were preserved), a missing artifact, or an artifact whose
    bytes differ from the stamped build all return False (rebuild).
    """
    try:
        stamp_file = _stamp_path()
        if not stamp_file.is_file():
            return False
        stamp = json.loads(stamp_file.read_text(encoding="utf-8"))
        if core_only and "core_inputs_hash" in stamp:
            expected = _aggregate_hash(_core_input_files(_input_files()))
            if stamp.get("core_inputs_hash") != expected:
                return False
        elif stamp.get("inputs_hash") != _inputs_hash():
            return False
        recorded = stamp.get("artifacts") or {}
        for path in _expected_artifacts(lean=lean, core_only=core_only):
            if not path.is_file():
                return False
            if recorded.get(path.name) != _artifact_sha(path):
                return False
        return True
    except (OSError, ValueError):
        return False


def _expected_artifact(*, lean: bool = False, core_only: bool = False) -> Path:
    """The kernel cdylib path the Python tests must actually load."""
    return _expected_artifacts(lean=lean, core_only=core_only)[0]


def _resolve_library() -> Path:
    """Resolve the cdylib through the product loader (single authority)."""
    src = str(ROOT / "src")
    if src not in sys.path:
        sys.path.insert(0, src)
    from core.native.loader import find_library

    return find_library()


def _load_for_handshake() -> object:
    """Load the resolved cdylib through the product loader (ABI handshake)."""
    src = str(ROOT / "src")
    if src not in sys.path:
        sys.path.insert(0, src)
    from core.native.loader import load_vayren_core

    return load_vayren_core()


def _post_build_freshness_error(*, lean: bool = False, core_only: bool = False) -> str | None:
    """Re-verify freshness after ensure_native, before any test launches.

    The build stamp records the PRE-build inputs manifest, so an input
    change during compilation shows up here as a hash mismatch in the SAME
    invocation - not merely on the next one. Returns the actionable error
    string, or None when current inputs still match the stamped build.
    """
    if native_fresh(lean=lean, core_only=core_only):
        return None
    return "Build inputs changed during compilation. Run verification again."


def _verify_loaded_artifact(*, lean: bool = False, core_only: bool = False) -> str | None:
    """Fail closed unless the loader resolves the expected release artifact.

    The loader is release-first with a debug fallback, so a stale/missing
    release DLL could otherwise be silently masked by an older debug build.
    An explicit `VAYREN_NATIVE_LIB` override is honoured (and announced);
    anything else resolving to a different path is an actionable error.
    Returns an error string, or None when the resolved artifact is correct.
    """
    expected = _expected_artifact(lean=lean, core_only=core_only)
    try:
        resolved = _resolve_library()
    except Exception as exc:  # noqa: BLE001 - loader errors must fail the gate loudly
        return f"native loader could not resolve an artifact: {exc}"
    override = os.environ.get("VAYREN_NATIVE_LIB", "").strip()
    if override:
        override_path = Path(os.path.abspath(os.path.expanduser(override)))
        if resolved == override_path:
            try:
                _load_for_handshake()
            except Exception as exc:  # noqa: BLE001 - handshake failure must fail closed
                return f"VAYREN_NATIVE_LIB override failed the loader ABI handshake: {exc}"
            print(
                f"[        NOTE] VAYREN_NATIVE_LIB override in use: {resolved} "
                "(trusted for ABI handshake only, not build provenance)",
                flush=True,
            )
            return None
    if resolved != expected:
        return (
            f"loader resolved {resolved}, expected release artifact {expected}; "
            "refusing to test against a fallback/wrong artifact. Build it with "
            "`python tools/build_rust.py --lean-build` (or --core-only) or unset "
            "VAYREN_NATIVE_LIB."
        )
    print(f"[        PASS] artifact guard: {resolved}", flush=True)
    return None


def ensure_native(
    env: dict[str, str], skip_build: bool, lean: bool = False, core_only: bool = False
) -> int:
    """Build the workspace unless --skip-build proves artifacts fresh.

    Lean mode mirrors `build_rust.py --lean-test` in both the freshness
    gate and the fallback build, so the six view release DLLs are never
    required (or built) on this path.
    """
    if skip_build and native_fresh(lean=lean, core_only=core_only):
        print("[        SKIP] rust build  (native artifacts fresh)", flush=True)
        return 0
    # The Rust kernels back execution/backtest/market tests: ensure the
    # cdylib exists before any partition imports the bridge (fail-closed).
    cmd = [sys.executable, "tools/build_rust.py"]
    if core_only:
        cmd.append("--core-only")
    elif lean:
        cmd.append("--lean-build")
    build = subprocess.run(
        cmd,
        env=env,
        capture_output=True,
        text=True,
    )
    if build.returncode != 0:
        print(build.stdout[-2000:] if build.stdout else "")
        print(build.stderr[-2000:] if build.stderr else "")
        print("[        FAIL] rust build  (native kernels required by the gate)")
        return 1
    print("[        PASS] rust build", flush=True)
    return 0


def _durations_path() -> Path:
    return ROOT / ".pytest_cache" / "vayren_step_durations.json"


def _load_step_durations() -> dict[str, float]:
    """Load historical per-step wall-clock seconds for LPT wave scheduling."""
    try:
        raw = json.loads(_durations_path().read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return {}
        return {
            str(k): float(v) for k, v in raw.items() if isinstance(v, (int, float)) and v >= 0.0
        }
    except (OSError, ValueError):
        return {}


def _save_step_durations(observed: dict[str, float]) -> None:
    """Persist rolling EMA step durations under `.pytest_cache` (gitignored)."""
    if not observed:
        return
    prev = _load_step_durations()
    merged = dict(prev)
    for key, val in observed.items():
        if key in merged:
            merged[key] = round(0.6 * val + 0.4 * merged[key], 3)
        else:
            merged[key] = round(val, 3)
    target = _durations_path()
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(merged, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    except OSError:
        return


def _order_lpt(
    wave: list[tuple[str, list[str], list[str]]],
    durations: dict[str, float],
) -> list[tuple[str, list[str], list[str]]]:
    """Schedule longest-expected steps first (LPT) to avoid tail stragglers."""
    return sorted(wave, key=lambda step: (-durations.get(step[0], 0.0), step[0]))


def _partition_files_lpt(
    files: list[str],
    shard_total: int,
    durations: dict[str, float] | None = None,
) -> list[list[str]]:
    """Deterministically bin-pack files into `shard_total` balanced shards (LPT).

    Guarantees union == set(files) and pairwise disjoint shards.
    """
    unique = sorted(dict.fromkeys(files))
    bins: list[list[str]] = [[] for _ in range(shard_total)]
    loads: list[float] = [0.0] * shard_total
    weights = durations or {}
    # Sort heaviest first (default equal weight = 1.0, alphabetical tie-break).
    ranked = sorted(unique, key=lambda f: (-weights.get(f, 1.0), f))
    for item in ranked:
        target = min(range(shard_total), key=lambda i: (loads[i], i))
        bins[target].append(item)
        loads[target] += weights.get(item, 1.0)
    return [sorted(b) for b in bins]


def _build_steps(
    parts: list[str],
    *,
    safe_parallel: bool,
    shard_index: int | None = None,
    shard_total: int | None = None,
) -> list[tuple[str, list[str], list[str]]]:
    """Expand partitions into (label, paths, extra_args) steps.

    Serial by default. With ``safe_parallel``, only the measured-safe groups
    named above gain bounded xdist args; the tools/tests partition splits
    into the proven-pure allowlist (parallel) plus a serial complement that
    includes the mutators and any unclassified file. The union of paths is
    always exactly PARTS - nothing dropped, nothing duplicated.
    Optional ``shard_index`` / ``shard_total`` splits parallel ``src/app/tests``
    deterministically via LPT bin-packing while keeping latency files on shard 0.
    """
    import importlib.util

    xdist_ok = importlib.util.find_spec("xdist") is not None
    parallel_args = ["-n", str(SAFE_PARALLEL_WORKERS), "--dist", "loadfile"] if xdist_ok else []
    use_shard = shard_index is not None and shard_total is not None and shard_total > 1
    durations = _load_step_durations() if use_shard else {}
    steps: list[tuple[str, list[str], list[str]]] = []
    for part in parts:
        if safe_parallel and part in SAFE_PARALLEL_PARTS:
            steps.append((part, [part], parallel_args))
        elif safe_parallel and part == "src/app/tests":
            latency = [f for f in APP_LATENCY_FILES if (ROOT / f).is_file()]
            latency_set = set(latency)
            parallel_app = sorted(
                f"src/app/tests/{p.name}"
                for p in (ROOT / "src" / "app" / "tests").glob("test_*.py")
                if f"src/app/tests/{p.name}" not in latency_set
            )
            if use_shard:
                assert shard_index is not None and shard_total is not None
                bins = _partition_files_lpt(parallel_app, shard_total, durations)
                parallel_app = bins[shard_index]
                if shard_index != 0:
                    latency = []
            if parallel_app:
                lbl = (
                    f"src/app/tests (parallel shard {shard_index}/{shard_total})"
                    if use_shard
                    else "src/app/tests (parallel)"
                )
                steps.append((lbl, parallel_app, parallel_args))
            if latency:
                steps.append(("src/app/tests (latency, serial)", latency, []))
        elif safe_parallel and part == "src/remote/tests":
            rem_lat = [f for f in REMOTE_LATENCY_FILES if (ROOT / f).is_file()]
            rem_lat_set = set(rem_lat)
            parallel_rem = sorted(
                f"src/remote/tests/{p.name}"
                for p in (ROOT / "src" / "remote" / "tests").glob("test_*.py")
                if f"src/remote/tests/{p.name}" not in rem_lat_set
            )
            if parallel_rem:
                steps.append(("src/remote/tests (parallel)", parallel_rem, parallel_args))
            if rem_lat:
                steps.append(("src/remote/tests (latency, serial)", rem_lat, []))
        elif safe_parallel and part == "tools/tests":
            pure = [f for f in PURE_TOOLS_FILES if (ROOT / f).is_file()]
            pure_set = set(pure)
            complement = sorted(
                f"tools/tests/{p.name}"
                for p in (ROOT / "tools" / "tests").glob("test_*.py")
                if f"tools/tests/{p.name}" not in pure_set
            )
            if pure:
                steps.append(("tools/tests (pure, parallel)", pure, parallel_args))
            if complement:
                steps.append(("tools/tests (serial complement)", complement, []))
        else:
            steps.append((part, [part], []))
    return steps


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Suite-partitioned pytest driver")
    parser.add_argument(
        "--skip-build",
        action="store_true",
        help="skip build_rust.py when native artifacts are provably fresh",
    )
    parser.add_argument(
        "--lean",
        action="store_true",
        help="lean test path: require only the kernel cdylib + shell binary "
        "(mirrors build_rust.py --lean-test; never needs the view DLLs)",
    )
    parser.add_argument(
        "--core-only",
        action="store_true",
        help="require only the kernel cdylib (for headless python tests that do not touch UI)",
    )
    parser.add_argument(
        "--only",
        nargs="*",
        default=[],
        choices=PARTS,
        help="run only these partitions (used by parallel CI domain sharding)",
    )
    parser.add_argument(
        "--exclude",
        nargs="*",
        default=[],
        choices=PARTS,
        help="skip these partitions (used by CI sharding: scripts/tests runs "
        "in parallel shard jobs instead; local runs keep everything)",
    )
    parser.add_argument(
        "--verify-core-only",
        action="store_true",
        help="verify cached/built kernel artifact stamp and ABI handshake without running pytest",
    )
    parser.add_argument(
        "--safe-parallel",
        action="store_true",
        help="bounded xdist (2 workers, loadfile) for the measured-safe groups "
        "only (execution+broker partitions and the pure tools allowlist); "
        "everything else stays serial",
    )
    parser.add_argument(
        "--fail-fast",
        action="store_true",
        help="stop on first test failure (-x) for rapid local feedback (never used in full CI)",
    )
    parser.add_argument(
        "--shard-index",
        type=int,
        default=None,
        help="0-based shard index for balanced CI splitting of src/app/tests",
    )
    parser.add_argument(
        "--shard-total",
        type=int,
        default=None,
        help="total shard count (>=2) for balanced CI splitting of src/app/tests",
    )
    args = parser.parse_args(argv)
    if (args.shard_index is None) != (args.shard_total is None):
        parser.error("--shard-index and --shard-total must be supplied together")
    if args.shard_total is not None and (
        args.shard_total < 2
        or args.shard_index is None
        or not (0 <= args.shard_index < args.shard_total)
    ):
        parser.error("require --shard-total >= 2 and 0 <= --shard-index < --shard-total")
    env = os.environ.copy()

    skip_build = args.skip_build or args.verify_core_only
    core_only = args.core_only or args.verify_core_only
    if ensure_native(env, skip_build, args.lean, core_only) != 0:
        return 1

    freshness_error = _post_build_freshness_error(lean=args.lean, core_only=core_only)
    if freshness_error is not None:
        print(f"[        FAIL] freshness guard: {freshness_error}", flush=True)
        return 1

    artifact_error = _verify_loaded_artifact(lean=args.lean, core_only=core_only)
    if artifact_error is not None:
        print(f"[        FAIL] artifact guard: {artifact_error}", flush=True)
        return 1

    if args.verify_core_only:
        return 0

    parts = [
        part for part in PARTS if (not args.only or part in args.only) and part not in args.exclude
    ]
    if not parts:
        print("no partitions selected (everything excluded)")
        return 1

    env["VAYREN_INCLUDED_SUITES"] = ",".join(parts)
    failed: list[str] = []
    observed_durations: dict[str, float] = {}
    total_start = time.perf_counter()
    steps = _build_steps(
        parts,
        safe_parallel=args.safe_parallel,
        shard_index=args.shard_index,
        shard_total=args.shard_total,
    )
    durations_hist = _load_step_durations()

    def _run_one_step(step: tuple[str, list[str], list[str]]) -> tuple[str, int, float]:
        label, paths, extra = step
        pytest_extra = [*extra, "-x"] if args.fail_fast else list(extra)
        start = time.perf_counter()
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                *paths,
                "-q",
                "--no-header",
                *pytest_extra,
            ],
            env=env,
        )
        return label, proc.returncode, time.perf_counter() - start

    if args.safe_parallel and len(steps) > 1:
        from concurrent.futures import ThreadPoolExecutor

        # Safe wave schedule across multi-core machines:
        #   Wave 1: app + fast pure product partitions (clean CPU budget for latency guards)
        #   Wave 2: strategy + execution + broker + remote
        #   Wave 3: tools pure (parallel, index readers)
        #   Wave 4: tools serial complement (live-tree mutators, strictly isolated)
        wave1_names = {
            "src/app/tests",
            "src/app/tests (parallel)",
            "src/core/tests",
            "src/data/tests",
            "src/market/tests",
            "src/backtest/tests",
            "src/risk/tests",
            "tools/forensics/tests",
        }
        wave1 = [
            s
            for s in steps
            if s[0] in wave1_names or s[0].startswith("src/app/tests (parallel shard ")
        ]
        wave1b = [s for s in steps if s[0] == "src/app/tests (latency, serial)"]
        wave2b = [s for s in steps if s[0] == "src/remote/tests (latency, serial)"]
        wave3 = [s for s in steps if s[0] == "tools/tests (pure, parallel)"]
        wave4 = [s for s in steps if "serial complement" in s[0]]
        assigned = {s[0] for s in wave1 + wave1b + wave2b + wave3 + wave4}
        wave2 = [s for s in steps if s[0] not in assigned]

        total_budget = _hardware_worker_budget()
        for wave in (wave1, wave1b, wave2, wave2b, wave3, wave4):
            if not wave:
                continue
            wave = _order_lpt(_rebalance_wave_workers(wave, budget=total_budget), durations_hist)
            if len(wave) == 1:
                label, rc, elapsed = _run_one_step(wave[0])
                observed_durations[label] = elapsed
                status = "PASS" if rc == 0 else f"FAIL rc={rc}"
                print(f"[{status:>12}] {label}  ({elapsed:.1f}s)", flush=True)
                if rc != 0:
                    failed.append(label)
                    if args.fail_fast:
                        break
            else:
                with ThreadPoolExecutor(max_workers=min(4, len(wave))) as pool:
                    for label, rc, elapsed in pool.map(_run_one_step, wave):
                        observed_durations[label] = elapsed
                        status = "PASS" if rc == 0 else f"FAIL rc={rc}"
                        print(f"[{status:>12}] {label}  ({elapsed:.1f}s)", flush=True)
                        if rc != 0:
                            failed.append(label)
                if failed and args.fail_fast:
                    break
    else:
        for step in steps:
            label, rc, elapsed = _run_one_step(step)
            observed_durations[label] = elapsed
            status = "PASS" if rc == 0 else f"FAIL rc={rc}"
            print(f"[{status:>12}] {label}  ({elapsed:.1f}s)", flush=True)
            if rc != 0:
                failed.append(label)
                if args.fail_fast:
                    break

    _save_step_durations(observed_durations)

    total = time.perf_counter() - total_start
    print("")
    print("SUITE PARTITION SUMMARY")
    passed = len(steps) - len(failed)
    print(f"  partitions passed: {passed}/{len(steps)}   total {total:.1f}s")
    if args.exclude:
        print(f"  excluded partitions: {sorted(args.exclude)}")
    if failed:
        print("  failed partitions:")
        for name in failed:
            print(f"    - {name}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
