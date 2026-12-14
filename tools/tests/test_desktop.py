"""Desktop launch + active-docs hygiene (Phase 7 §12/§15, §10 verdicts).

Desktop shortcut test runs only on Windows with the shortcut present
(CI runs Ubuntu -> skipped there); everything else is cross-platform.
Doc/retention checks pin the Phase 7 cleanup verdicts: active docs must not
reference verified-deleted files, and the retention ledger must stay healthy
(all retained files exist, no migrated record points at a live file).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("VAYREN_SCOPE_BENCH_NESTED") == "1",
    reason="nested benchmark run (outer full-validation in progress)",
)

SCRIPTS_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SCRIPTS_DIR))

ROOT = SCRIPTS_DIR.parent
# build_rust.py names the debug shell binary per platform (cargo adds .exe
# on Windows only); the existence check below must match the builder.
_BIN_NAME = "vayren-shell.exe" if sys.platform == "win32" else "vayren-shell"
EXPECTED_BINARY = ROOT / "target" / "debug" / _BIN_NAME

ACTIVE_DOCS = [
    "AI_ENTRY.md",
    "AGENTS.md",
    "README.md",
    "docs/architecture.md",
    "docs/event_catalog.md",
    "docs/module_contracts.md",
    "src/app/README.md",
    "src/strategy/README.md",
    "src/broker/README.md",
    "tools/README.md",
    "tools/forensics/README.md",
]

# NOTE: runs/scoreboard/speed jsonl paths are intentionally absent here — the
# harnesses recreate those outputs at runtime (missing files are tolerated),
# so docs describing the live tool paths are not stale.
DELETED_NAMES = [
    "seed_sample_db",
    "benchmark_corpus.md",
    "core/tests/helpers",
    "chart_view.slint",
    "core/observable",
]


def _shortcut_target() -> tuple[str, str] | None:
    """Resolve VAYREN.lnk via the shell (Windows only). Returns (target, args)."""
    lnk = Path("C:/Users/visha/Desktop/VAYREN.lnk")
    if sys.platform != "win32" or not lnk.is_file():
        return None
    script = (
        "$sh = New-Object -ComObject WScript.Shell; "
        "$lnk = $sh.CreateShortcut('C:/Users/visha/Desktop/VAYREN.lnk'); "
        '"TARGET:$($lnk.TargetPath)|ARGS:$($lnk.Arguments)"'
    )
    proc = subprocess.run(
        ["powershell", "-NoProfile", "-Command", script],
        capture_output=True,
        text=True,
        timeout=60,
    )
    if proc.returncode != 0 or "TARGET:" not in proc.stdout:
        raise RuntimeError(f"shortcut unreadable: {proc.stderr.strip()}")
    payload = proc.stdout[proc.stdout.index("TARGET:") :].strip()
    target = payload.split("|ARGS:")
    return target[0].replace("TARGET:", ""), target[1] if len(target) > 1 else ""


def test_shell_binary_exists() -> None:
    assert EXPECTED_BINARY.is_file() or (ROOT / "target" / "release" / _BIN_NAME).is_file(), (
        "shell binary must exist in target/debug or target/release"
    )


def test_shell_accepts_data_dirs() -> None:
    main_rs = (ROOT / "crates" / "vayren-shell" / "src" / "main.rs").read_text(encoding="utf-8")
    assert "--data-dir" in main_rs and "--strategy-dir" in main_rs


def test_shell_spawns_backend_itself() -> None:
    bridge_path = ROOT / "crates" / "vayren-shell" / "src" / "python_bridge.rs"
    bridge = bridge_path.read_text(encoding="utf-8")
    assert "app.headless" in bridge, "shell must spawn the headless backend directly"


@pytest.mark.skipif(
    sys.platform != "win32" or not Path("C:/Users/visha/Desktop/VAYREN.lnk").is_file(),
    reason="desktop shortcut present on Windows dev machine only",
)
def test_desktop_shortcut_launches_rust_directly() -> None:
    resolved = _shortcut_target()
    assert resolved is not None
    target, args = resolved
    assert target.lower().endswith("vayren-shell.exe"), (
        f"shortcut must target the Rust binary: {target}"
    )
    assert "python" not in target.lower(), "no Python launcher in the desktop path"
    assert "launch_native" not in args, "shortcut must bypass scripts/launch_native.py"
    # Shortcut keeps the canonical local data/strategy directories and never
    # forces --local or leaks tokens/secrets in argv; packaged auto-remote
    # routing lives in vayren_remote_client::launch::resolve_launch_mode.
    assert "--data-dir" in args and "--strategy-dir" in args, (
        f"shortcut must preserve canonical --data-dir and --strategy-dir args: {args}"
    )
    assert "--local" not in args, "shortcut must not contain --local override"
    low_args = args.lower()
    assert "token" not in low_args and "secret" not in low_args, (
        "shortcut args must never embed credentials"
    )


def test_production_build_remote_first_guard() -> None:
    """Build & CI guard: production desktop binary must configure packaged-remote."""
    # 1. Feature definition in vayren-shell Cargo.toml
    shell_cargo = (ROOT / "crates" / "vayren-shell" / "Cargo.toml").read_text(encoding="utf-8")
    assert "packaged-remote = []" in shell_cargo, (
        "vayren-shell must declare packaged-remote feature"
    )

    # 2. Build driver build_rust.py builds with --features packaged-remote
    build_driver = (ROOT / "tools" / "build_rust.py").read_text(encoding="utf-8")
    assert "--features" in build_driver and "packaged-remote" in build_driver, (
        "build_rust.py package mode must build with packaged-remote feature"
    )

    # 3. Makefile defines `make exe` invoking python tools/build_rust.py --package
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    assert "exe:" in makefile and "build_rust.py --package" in makefile, (
        "Makefile must wire `exe:` target to build_rust.py --package"
    )

    # 4. Fail-closed assertion in vayren-shell main.rs & launch.rs remote contract
    shell_main = (ROOT / "crates" / "vayren-shell" / "src" / "main.rs").read_text(encoding="utf-8")
    assert "PRODUCTION STARTUP ASSERTION FAILED" in shell_main, (
        "vayren-shell main.rs must guard packaged-remote against silent local fallback"
    )
    launch_rs = (ROOT / "crates" / "vayren-remote-client" / "src" / "launch.rs").read_text(
        encoding="utf-8"
    )
    assert "if packaged_remote_default" in launch_rs and "LaunchMode::Remote" in launch_rs, (
        "launch.rs must default packaged builds to LaunchMode::Remote regardless of --data-dir"
    )


def test_no_stale_deleted_refs_in_active_docs() -> None:
    offenders: list[str] = []
    for rel in ACTIVE_DOCS:
        path = ROOT / rel
        assert path.is_file(), f"ACTIVE_DOCS lists missing file: {rel}"
        text = path.read_text(encoding="utf-8")
        for name in DELETED_NAMES:
            if name in text:
                offenders.append(f"{rel}: {name}")
    assert offenders == [], f"stale references to deleted files: {offenders}"


def test_retention_ledger_healthy() -> None:
    retention_path = ROOT / "docs" / "language_retention.json"
    retention = json.loads(retention_path.read_text(encoding="utf-8"))
    # Compact schema lock: only live per-file entries (no history objects).
    assert "migrated" not in retention, "migrated ledger must stay removed"
    assert "classes" not in retention, "class-level docs must stay removed"
    assert set(retention.keys()) >= {"files"}
    for path, entry in retention["files"].items():
        state = entry.get("state", "") if isinstance(entry, dict) else ""
        if state in ("TEMPORARILY_RETAINED", "EXEMPT_WITH_JUSTIFICATION", "MIGRATION_REQUIRED"):
            assert (ROOT / path).is_file(), f"retained file missing: {path}"
            for field in ("reason", "migration_target", "migration_condition"):
                assert entry.get(field), f"{path}: missing '{field}'"
