"""Build the Rust workspace (AI_ENTRY.md §1: Rust owns core/perf).

Builds the `vayren-core` cdylib (release) consumed by the Python boundary
via ctypes, the six `vayren-*-view` cdylibs (release, one batched
invocation sharing a single shell build) hosting the native Slint view
screens, builds the `vayren-shell` native UI binary (debug), and verifies
the ABI handshake. `--test` also runs `cargo test` for the whole
workspace. `--lean-test` is the CI test path: core release + shell debug
+ workspace tests, skipping the six consumer-less view release DLLs.
Fail-closed: any cargo failure exits nonzero with the log tail.
"""

from __future__ import annotations

import argparse
import os
import platform
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _lib_name() -> str:
    system = platform.system().lower()
    if system.startswith("win"):
        return "vayren_core.dll"
    if system == "darwin":
        return "libvayren_core.dylib"
    return "libvayren_core.so"


def _view_lib_name() -> str:
    system = platform.system().lower()
    if system.startswith("win"):
        return "vayren_portfolio_view.dll"
    if system == "darwin":
        return "libvayren_portfolio_view.dylib"
    return "libvayren_portfolio_view.so"


def _live_lib_name() -> str:
    system = platform.system().lower()
    if system.startswith("win"):
        return "vayren_live_view.dll"
    if system == "darwin":
        return "libvayren_live_view.dylib"
    return "libvayren_live_view.so"


def _lab_lib_name() -> str:
    system = platform.system().lower()
    if system.startswith("win"):
        return "vayren_strategy_lab_view.dll"
    if system == "darwin":
        return "libvayren_strategy_lab_view.dylib"
    return "libvayren_strategy_lab_view.so"


def _system_lib_name() -> str:
    system = platform.system().lower()
    if system.startswith("win"):
        return "vayren_system_view.dll"
    if system == "darwin":
        return "libvayren_system_view.dylib"
    return "libvayren_system_view.so"


def _research_lib_name() -> str:
    system = platform.system().lower()
    if system.startswith("win"):
        return "vayren_research_view.dll"
    if system == "darwin":
        return "libvayren_research_view.dylib"
    return "libvayren_research_view.so"


def _market_lib_name() -> str:
    system = platform.system().lower()
    if system.startswith("win"):
        return "vayren_market_view.dll"
    if system == "darwin":
        return "libvayren_market_view.dylib"
    return "libvayren_market_view.so"


def _bin_name() -> str:
    system = platform.system().lower()
    return "vayren-shell.exe" if system.startswith("win") else "vayren-shell"


VIEW_PACKAGES = (
    "vayren-portfolio-view",
    "vayren-live-view",
    "vayren-system-view",
    "vayren-strategy-lab-view",
    "vayren-research-view",
    "vayren-market-view",
)


def _failure_summary(output: str, limit: int = 40) -> list[str]:
    """High-signal failure lines (test names, panics, errors).

    Cargo output on failure can be megabytes; the tail alone hid the failing
    test name twice (Day-5 CI diagnoses). This prints at most `limit`
    matching lines so the culprit is always visible.
    """
    patterns = ("FAILED", "panicked", "test result: FAILED", "could not compile", "error[")
    hits = [line for line in output.splitlines() if any(p in line for p in patterns)]
    return hits[:limit]


def cargo_env() -> dict[str, str]:
    """Return environment enabling local `sccache` wrapper when installed and unset."""
    env = os.environ.copy()
    if "RUSTC_WRAPPER" not in env and shutil.which("sccache") is not None:
        env["RUSTC_WRAPPER"] = "sccache"
    return env


def _run(argv: list[str]) -> int:
    print(f"+ {' '.join(argv)}", flush=True)
    # Stream live and decode as UTF-8 with replacement: cargo speaks UTF-8
    # while the Windows locale default is cp1252, and one undecodable byte
    # must never kill the driver mid-build (observed: rc=1, empty log tail).
    # Live streaming also keeps long silent compiles visible to the caller.
    proc = subprocess.Popen(
        argv,
        cwd=ROOT,
        env=cargo_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert proc.stdout is not None  # Popen with stdout=PIPE guarantees it
    lines: list[str] = []
    for line in proc.stdout:
        lines.append(line)
        sys.stdout.write(line)
        sys.stdout.flush()
    rc = proc.wait()
    if rc != 0:
        output = "".join(lines)
        print(f"cargo failed (rc={rc}):\n{output[-3000:]}")
        for line in _failure_summary(output):
            print(f"  ! {line.strip()[:200]}", flush=True)
    return rc


def _phase(name: str) -> None:
    """Timestamp a build phase (CI wall-clock attribution, stdout only)."""
    print(f"[{time.strftime('%H:%M:%S')}] PHASE {name}", flush=True)


def _build_shell_debug() -> int:
    """Build the debug shell binary (desktop runtime + dev test target)."""
    rc = _run(["cargo", "build", "-p", "vayren-shell", "--manifest-path", "Cargo.toml"])
    if rc != 0:
        return rc
    shell_bin = ROOT / "target" / "debug" / _bin_name()
    if not shell_bin.is_file():
        print(f"ERROR: expected native UI binary missing after build: {shell_bin}")
        return 1
    print(f"built {shell_bin} ({shell_bin.stat().st_size} bytes)")
    return 0


def _build_shell_package() -> int:
    """Build the official production remote-first desktop shell binary."""
    rc = _run(
        [
            "cargo",
            "build",
            "--release",
            "-p",
            "vayren-shell",
            "--features",
            "packaged-remote",
            "--manifest-path",
            "Cargo.toml",
        ]
    )
    if rc != 0:
        return rc
    shell_bin = ROOT / "target" / "release" / _bin_name()
    if not shell_bin.is_file():
        print(f"ERROR: expected packaged release binary missing after build: {shell_bin}")
        return 1
    print(f"built packaged remote shell {shell_bin} ({shell_bin.stat().st_size} bytes)")
    return 0


def _sync_desktop_shortcut(release_bin: Path) -> None:
    """Ensure desktop shortcut points to the production binary with no --local flag.

    Existing arguments are preserved (minus ``--local``); a fresh shortcut
    gets the canonical launch arguments so it satisfies the desktop smoke
    test (Rust binary direct, ``--data-dir`` + ``--strategy-dir`` present).
    """
    if sys.platform != "win32":
        return
    lnk = Path("C:/Users/visha/Desktop/VAYREN.lnk")
    if not lnk.parent.is_dir():
        return
    try:
        try:
            from tools.launch_native import default_data_dir, default_strategy_dir
        except ImportError:
            from launch_native import default_data_dir, default_strategy_dir

        canonical = f"--data-dir {default_data_dir()} --strategy-dir {default_strategy_dir()}"
    except Exception:
        canonical = ""
    icon = ROOT / "tools" / "assets" / "vayren_desktop.ico"
    script = (
        f"$sh = New-Object -ComObject WScript.Shell; "
        f"$lnk = $sh.CreateShortcut('{lnk}'); "
        f"$args = $lnk.Arguments; "
        f"if ($args) {{ $args = $args -replace '--local', '' }}; "
        f"if (-not $args) {{ $args = '{canonical}' }}; "
        f"$lnk.TargetPath = '{release_bin}'; "
        f"$lnk.WorkingDirectory = '{ROOT}'; "
        f"$lnk.Arguments = $args.Trim(); "
        f"if (Test-Path '{icon}') {{ $lnk.IconLocation = '{icon},0' }}; "
        f"$lnk.Save()"
    )
    proc = subprocess.run(
        ["powershell", "-NoProfile", "-Command", script],
        capture_output=True,
        text=True,
    )
    if proc.returncode == 0:
        print(f"desktop shortcut synced -> {release_bin}")


def _run_workspace_tests() -> int:
    """Run the full workspace test suite (never narrowed, never skipped)."""
    return _run(["cargo", "test", "--workspace", "--manifest-path", "Cargo.toml"])


def _main_impl(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build the Rust workspace")
    parser.add_argument("--test", action="store_true", help="run `cargo test` too")
    parser.add_argument(
        "--lean-test",
        action="store_true",
        help="lean test path: core release + shell debug + workspace tests, "
        "skipping the six consumer-less view release DLLs (test gate only; "
        "packaging still uses the full path)",
    )
    parser.add_argument(
        "--lean-build",
        action="store_true",
        help="lean build only: core release + shell debug, no tests (CI "
        "runs the workspace tests in parallel jobs instead)",
    )
    parser.add_argument(
        "--core-only",
        action="store_true",
        help="build kernel cdylib only (no shell, no views)",
    )
    parser.add_argument(
        "--package",
        action="store_true",
        help="build official production remote-first desktop package "
        "(core + views + packaged shell)",
    )
    parser.add_argument(
        "--check-only", action="store_true", help="verify the cdylib exists + handshake"
    )
    args = parser.parse_args(argv)

    if shutil.which("cargo") is None:
        print("ERROR: `cargo` not on PATH (install the Rust toolchain, then re-run).")
        return 2

    if args.check_only:
        sys.path.insert(0, str(ROOT / "src"))
        from core.native.loader import load_vayren_core

        load_vayren_core()
        print("native handshake OK")
        return 0

    _phase("release core cdylib")
    rc = _run(["cargo", "build", "--release", "-p", "vayren-core", "--manifest-path", "Cargo.toml"])
    if rc != 0:
        return rc
    lib = ROOT / "target" / "release" / _lib_name()
    if not lib.is_file():
        print(f"ERROR: expected cdylib missing after build: {lib}")
        return 1
    print(f"built {lib} ({lib.stat().st_size} bytes)")

    if args.core_only:
        return 0

    if args.lean_build:
        # Lean build only (CI splits the test phase across parallel jobs):
        # shipped kernel + debug shell, no workspace tests here.
        _phase("debug shell binary")
        return _build_shell_debug()

    if args.lean_test:
        # Lean test path (verified Day-4): the test gate needs the shipped
        # kernel (vayren_core release) + the debug shell + workspace tests.
        # The six view release DLLs have no in-repo consumer on this path,
        # so the batched view invocation below is skipped entirely.
        _phase("debug shell binary")
        rc = _build_shell_debug()
        if rc != 0:
            return rc
        _phase("workspace tests")
        return _run_workspace_tests()

    _phase("view release DLLs (batched)")
    rc = _run(
        [
            "cargo",
            "build",
            "--release",
            "-p",
            "vayren-portfolio-view",
            "-p",
            "vayren-live-view",
            "-p",
            "vayren-system-view",
            "-p",
            "vayren-strategy-lab-view",
            "-p",
            "vayren-research-view",
            "-p",
            "vayren-market-view",
            "--manifest-path",
            "Cargo.toml",
        ]
    )
    if rc != 0:
        return rc
    # Batched single invocation (Day-2 A/B: one shared shell build instead of
    # one per view). Same artifacts, same profile — only scheduling changed.
    for label, lib in (
        ("portfolio view", ROOT / "target" / "release" / _view_lib_name()),
        ("live view", ROOT / "target" / "release" / _live_lib_name()),
        ("system view", ROOT / "target" / "release" / _system_lib_name()),
        ("strategy lab view", ROOT / "target" / "release" / _lab_lib_name()),
        ("research view", ROOT / "target" / "release" / _research_lib_name()),
        ("market view", ROOT / "target" / "release" / _market_lib_name()),
    ):
        if not lib.is_file():
            print(f"ERROR: expected {label} cdylib missing after build: {lib}")
            return 1
    print(f"built {lib} ({lib.stat().st_size} bytes)")

    if args.package:
        rc = _build_shell_package()
        if rc != 0:
            return rc
        _sync_desktop_shortcut(ROOT / "target" / "release" / _bin_name())
        if args.test:
            rc = _run_workspace_tests()
            if rc != 0:
                return rc
        print("Official production desktop package ready (remote-default).")
        return 0

    rc = _build_shell_debug()
    if rc != 0:
        return rc

    if args.test:
        rc = _run_workspace_tests()
        if rc != 0:
            return rc
    return 0


def _write_stamp(files: dict[str, str] | None = None) -> None:
    """Record the build stamp (pre-build inputs manifest + artifact hashes).

    Lazy import: run_tests' freshness gate is the consumer, and importing it
    at module load would couple every build invocation to its full surface.
    A stamp failure must never fail an otherwise-successful build; the next
    run_tests invocation simply treats the artifacts as not fresh. The
    manifest passed in is computed BEFORE the build, so inputs changed
    during the build keep their old hash here and are caught next time.
    """
    try:
        import run_tests

        run_tests._write_build_stamp(files=files)
    except Exception as exc:  # noqa: BLE001
        print(f"WARNING: could not write build stamp: {exc}", flush=True)


def main(argv: list[str] | None = None) -> int:
    effective = list(argv) if argv is not None else sys.argv[1:]
    pre_files: dict[str, str] | None = None
    if "--check-only" not in effective:
        try:
            import run_tests

            pre_files = run_tests._input_files()
            touched = run_tests._touch_changed_inputs(pre_files)
            if touched:
                print(
                    f"[build] touched {len(touched)} input(s) changed vs stamp "
                    "so cargo recompiles exactly those crates",
                    flush=True,
                )
        except Exception as exc:  # noqa: BLE001 - freshness prep must not mask build errors
            print(f"WARNING: input-touch prep failed: {exc}", flush=True)
            pre_files = None
    rc = _main_impl(argv)
    if rc == 0 and "--check-only" not in effective:
        _write_stamp(pre_files)
    return rc


if __name__ == "__main__":
    # Cargo output carries UTF-8; the Windows console/pipe default is cp1252.
    # Reconfigure the write side too so progress glyphs can never raise.
    # `getattr` keeps this pyright-clean: `sys.stdout` is typed as TextIO,
    # which has no static `reconfigure` even though real streams do.
    reconfigure = getattr(sys.stdout, "reconfigure", None)
    if reconfigure is not None:
        reconfigure(encoding="utf-8", errors="replace")
    raise SystemExit(main())
