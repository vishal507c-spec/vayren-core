"""Tests for the partitioned runner's fail-closed --skip-build (run_tests.py).

The freshness gate must never skip a needed build: a missing stamp, an
inputs-hash mismatch (source content, toolchain or flags changed - even
with preserved timestamps), a missing artifact, or artifact bytes that
differ from the stamped build all force the build. Only a stamp-verified
tree may skip.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SCRIPTS_DIR))

import run_tests  # noqa: E402


@pytest.fixture
def _fake_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "repo"
    (root / "target" / "release").mkdir(parents=True)
    (root / "target" / "debug").mkdir(parents=True)
    monkeypatch.setattr(run_tests, "ROOT", root)
    return root


def _touch(path: Path, mtime_ns: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("x", encoding="utf-8")
    import os

    os.utime(path, ns=(mtime_ns, mtime_ns))


def _make_tree(root: Path, *, fresh: bool) -> None:
    base = 1_700_000_000_000_000_000
    for artifact in run_tests._expected_artifacts():
        _touch(root / artifact.relative_to(run_tests.ROOT), base + 100)
    source = root / "crates" / "vayren-core" / "src" / "lib.rs"
    _touch(source, base)
    run_tests._write_build_stamp()
    if not fresh:
        # Content changed after the stamped build (mtime-only touches with
        # identical content correctly stay fresh under the hash gate).
        source.write_text("y", encoding="utf-8")


def test_expected_artifacts_cover_build_chain() -> None:
    names = [p.name for p in run_tests._expected_artifacts()]
    assert len(names) == 8  # 7 release cdylibs + shell binary
    assert any("vayren_core" in name for name in names)
    assert any("shell" in name for name in names)


def test_lean_artifacts_cover_kernel_and_shell_only() -> None:
    names = [p.name for p in run_tests._expected_artifacts(lean=True)]
    assert len(names) == 2  # kernel cdylib + shell binary, never the views
    assert any("vayren_core" in name for name in names)
    assert any("shell" in name for name in names)


def test_core_only_artifacts_cover_kernel_only() -> None:
    names = [p.name for p in run_tests._expected_artifacts(core_only=True)]
    assert len(names) == 1  # kernel cdylib only
    assert any("vayren_core" in name for name in names)


def test_lean_fresh_ignores_missing_view_dlls(_fake_root: Path) -> None:
    base = 1_700_000_000_000_000_000
    for artifact in run_tests._expected_artifacts(lean=True):
        _touch(_fake_root / artifact.relative_to(run_tests.ROOT), base + 100)
    source = _fake_root / "crates" / "vayren-core" / "src" / "lib.rs"
    _touch(source, base)
    run_tests._write_build_stamp()
    assert run_tests.native_fresh(lean=True) is True
    assert run_tests.native_fresh() is False  # full set still needs the views


def test_missing_artifacts_force_build(_fake_root: Path) -> None:
    assert run_tests.native_fresh() is False


def test_fresh_tree_may_skip(_fake_root: Path) -> None:
    _make_tree(_fake_root, fresh=True)
    assert run_tests.native_fresh() is True


def test_stale_source_forces_build(_fake_root: Path) -> None:
    _make_tree(_fake_root, fresh=False)
    assert run_tests.native_fresh() is False


def test_preserved_mtime_edit_is_not_fresh(_fake_root: Path) -> None:
    import os as _os

    _make_tree(_fake_root, fresh=True)
    assert run_tests.native_fresh() is True
    source = _fake_root / "crates" / "vayren-core" / "src" / "lib.rs"
    before = source.stat()
    source.write_text("y", encoding="utf-8")
    _os.utime(source, ns=(before.st_atime_ns, before.st_mtime_ns))
    # Content changed but timestamp preserved: hash gate must still refuse.
    assert run_tests.native_fresh() is False


def test_touch_changed_inputs_only_touches_changed_files(_fake_root: Path) -> None:
    import os as _os

    _make_tree(_fake_root, fresh=True)
    source = _fake_root / "crates" / "vayren-core" / "src" / "lib.rs"
    other = _fake_root / "crates" / "vayren-core" / "src" / "other.rs"
    _touch(other, 1_700_000_100_000_000_000)
    run_tests._write_build_stamp()
    source_before = source.stat().st_mtime_ns
    other_before = other.stat().st_mtime_ns
    source.write_text("z", encoding="utf-8")
    _os.utime(source, ns=(source_before, source_before))

    touched = run_tests._touch_changed_inputs(run_tests._input_files())
    assert touched == ["crates/vayren-core/src/lib.rs"]
    assert source.stat().st_mtime_ns > source_before
    assert other.stat().st_mtime_ns == other_before


def test_unreadable_tree_forces_build(monkeypatch: pytest.MonkeyPatch, _fake_root: Path) -> None:
    _make_tree(_fake_root, fresh=True)

    def _boom(root: Path | None = None) -> str:  # noqa: ARG001
        raise OSError("unreadable inputs")

    monkeypatch.setattr(run_tests, "_inputs_hash", _boom)
    assert run_tests.native_fresh() is False


def test_skip_build_skips_subprocess(_fake_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _make_tree(_fake_root, fresh=True)
    calls: list[list[str]] = []
    real_run = run_tests.subprocess.run

    def _fail(argv: list[str], **kwargs: object) -> object:  # noqa: ARG001
        if any("build_rust.py" in str(part) for part in argv):
            calls.append(argv)
            raise AssertionError("build must be skipped")
        return real_run(argv, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(run_tests.subprocess, "run", _fail)
    assert run_tests.ensure_native({}, True) == 0
    assert calls == []


def test_stale_tree_builds_even_with_skip_flag(
    _fake_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_tree(_fake_root, fresh=False)

    class _Proc:
        returncode = 0
        stdout = ""
        stderr = ""

    monkeypatch.setattr(run_tests.subprocess, "run", lambda *a, **k: _Proc())  # noqa: ARG005
    assert run_tests.ensure_native({}, True) == 0


def test_lean_fallback_builds_lean_build_only(
    _fake_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cmds: list[list[str]] = []

    class _Proc:
        returncode = 0
        stdout = ""
        stderr = ""

    def _record(argv: list[str], **kwargs: object) -> object:  # noqa: ARG001
        cmds.append(argv)
        return _Proc()

    monkeypatch.setattr(run_tests.subprocess, "run", _record)
    assert run_tests.ensure_native({}, False, lean=True) == 0
    # Build-only fallback: cargo decides freshness (flags/toolchain included);
    # workspace tests belong to the rust stage, never duplicated here.
    assert cmds == [[run_tests.sys.executable, "tools/build_rust.py", "--lean-build"]]
    assert run_tests.ensure_native({}, False, lean=False) == 0
    assert cmds[-1] == [run_tests.sys.executable, "tools/build_rust.py"]


def test_parts_stays_tuple_literal() -> None:
    # Shape guard only (AST-parsed by test_gate_coverage): PARTS must stay a
    # tuple literal of test directories. The COUNT is owned by
    # test_gate_coverage.test_every_tests_dir_in_partitioned_runner — pinning
    # it here just re-asserts a number and rots the moment a chapter gains a
    # tests/ dir.
    assert isinstance(run_tests.PARTS, tuple)
    assert all(isinstance(part, str) and part.endswith("/tests") for part in run_tests.PARTS)


def test_artifact_guard_accepts_expected_release(
    _fake_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    expected = run_tests._expected_artifact(lean=True)
    expected.parent.mkdir(parents=True, exist_ok=True)
    expected.write_text("x", encoding="utf-8")
    monkeypatch.setattr(run_tests, "_resolve_library", lambda: expected)
    monkeypatch.delenv("VAYREN_NATIVE_LIB", raising=False)
    assert run_tests._verify_loaded_artifact(lean=True) is None


def test_artifact_guard_rejects_debug_fallback(
    _fake_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    expected = run_tests._expected_artifact(lean=True)
    debug_path = _fake_root / "target" / "debug" / expected.name
    debug_path.parent.mkdir(parents=True, exist_ok=True)
    debug_path.write_text("x", encoding="utf-8")
    monkeypatch.setattr(run_tests, "_resolve_library", lambda: debug_path)
    monkeypatch.delenv("VAYREN_NATIVE_LIB", raising=False)
    error = run_tests._verify_loaded_artifact(lean=True)
    assert error is not None and "expected release artifact" in error


def test_artifact_guard_honours_explicit_override(
    _fake_root: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    custom = tmp_path / "custom_core.dll"
    custom.write_text("x", encoding="utf-8")
    monkeypatch.setattr(run_tests, "_resolve_library", lambda: custom)
    monkeypatch.setattr(run_tests, "_load_for_handshake", lambda: object())
    monkeypatch.setenv("VAYREN_NATIVE_LIB", str(custom))
    assert run_tests._verify_loaded_artifact(lean=True) is None


def _record_launches(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    import subprocess as _sp

    real_run = run_tests.subprocess.run
    launches: list[list[str]] = []

    def _recording(argv: list[str], **kwargs: object) -> object:
        if argv and "rustc" in str(argv[0]):
            return real_run(argv, **kwargs)  # type: ignore[arg-type]
        launches.append(list(argv))
        return _sp.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(run_tests.subprocess, "run", _recording)
    monkeypatch.setattr(
        run_tests,
        "_build_steps",
        lambda *_a, **_k: [("fake-part", ["src/data/tests"], [])],
    )
    return launches


def test_main_launches_tests_when_inputs_stable(
    _fake_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_tree(_fake_root, fresh=True)
    expected = run_tests._expected_artifact(lean=True)
    monkeypatch.setattr(run_tests, "_resolve_library", lambda: expected)
    monkeypatch.setattr(run_tests, "ensure_native", lambda *_a, **_k: 0)
    monkeypatch.delenv("VAYREN_NATIVE_LIB", raising=False)
    launches = _record_launches(monkeypatch)
    assert run_tests.main(["--lean"]) == 0
    assert len(launches) == 1


def test_main_stops_when_inputs_change_during_build(
    _fake_root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _make_tree(_fake_root, fresh=True)
    source = _fake_root / "crates" / "vayren-core" / "src" / "lib.rs"

    def _ensure_then_change(*_a: object, **_k: object) -> int:
        # Deterministic during-build change: input mutates after the build
        # (and its stamp) completed, inside the same invocation.
        source.write_text("changed-during-build", encoding="utf-8")
        return 0

    monkeypatch.setattr(run_tests, "ensure_native", _ensure_then_change)
    monkeypatch.delenv("VAYREN_NATIVE_LIB", raising=False)
    launches = _record_launches(monkeypatch)
    assert run_tests.main(["--lean"]) == 1
    assert launches == []
    out = capsys.readouterr().out
    assert "Build inputs changed during compilation. Run verification again." in out


def test_main_never_launches_tests_when_build_fails(
    _fake_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_tree(_fake_root, fresh=True)
    monkeypatch.setattr(run_tests, "ensure_native", lambda *_a, **_k: 1)
    launches = _record_launches(monkeypatch)
    assert run_tests.main(["--lean"]) == 1
    assert launches == []


def test_core_only_freshness_ignores_unrelated_view_crates_and_supports_only_flag(
    _fake_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_tree(_fake_root, fresh=True)
    # Editing an unrelated UI crate must keep core_only=True fresh while lean=True invalidates.
    ui_file = _fake_root / "crates" / "vayren-market-view" / "ui" / "market_host.slint"
    ui_file.parent.mkdir(parents=True, exist_ok=True)
    ui_file.write_text("export component MarketHost {}\n", encoding="utf-8")
    assert run_tests.native_fresh(core_only=True) is True
    assert run_tests.native_fresh(lean=True) is False

    # Editing crates/vayren-core invalidates core_only=True immediately.
    core_file = _fake_root / "crates" / "vayren-core" / "src" / "lib.rs"
    core_file.write_text("pub fn changed() -> u32 { 1 }\n", encoding="utf-8")
    assert run_tests.native_fresh(core_only=True) is False

    # Verify --only filters PARTS without dropping guard checks.
    _make_tree(_fake_root, fresh=True)
    expected = run_tests._expected_artifact(core_only=True)
    monkeypatch.setattr(run_tests, "_resolve_library", lambda: expected)
    monkeypatch.delenv("VAYREN_NATIVE_LIB", raising=False)
    assert run_tests.main(["--verify-core-only"]) == 0
    steps = run_tests._build_steps(["src/core/tests"], safe_parallel=False)
    assert [s[0] for s in steps] == ["src/core/tests"]


def test_remote_latency_runs_isolated_after_wave2_parallel_steps(
    _fake_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_tree(_fake_root, fresh=True)
    rem_lat = _fake_root / "src" / "remote" / "tests" / "test_snapshot_wedge_repro.py"
    rem_lat.parent.mkdir(parents=True, exist_ok=True)
    rem_lat.write_text("def test_ok(): pass\n", encoding="utf-8")
    rem_par = _fake_root / "src" / "remote" / "tests" / "test_protocol.py"
    rem_par.write_text("def test_ok(): pass\n", encoding="utf-8")
    brk = _fake_root / "src" / "broker" / "tests" / "test_registry.py"
    brk.parent.mkdir(parents=True, exist_ok=True)
    brk.write_text("def test_ok(): pass\n", encoding="utf-8")

    expected = run_tests._expected_artifact(lean=True)
    monkeypatch.setattr(run_tests, "_resolve_library", lambda: expected)
    monkeypatch.setattr(run_tests, "ensure_native", lambda *_a, **_k: 0)
    monkeypatch.delenv("VAYREN_NATIVE_LIB", raising=False)

    order: list[tuple[str, ...]] = []
    orig_run = run_tests.subprocess.run

    class _FakeProc:
        returncode = 0
        stdout = ""

    def _recording(cmd: list[str], **kwargs: object) -> object:
        if len(cmd) >= 3 and cmd[1:3] == ["-m", "pytest"]:
            order.append(tuple(cmd))
            return _FakeProc()
        return orig_run(cmd, **kwargs)  # type: ignore[call-overload]

    monkeypatch.setattr(run_tests.subprocess, "run", _recording)
    assert (
        run_tests.main(
            ["--lean", "--safe-parallel", "--only", "src/broker/tests", "src/remote/tests"]
        )
        == 0
    )
    assert len(order) == 3
    assert "test_snapshot_wedge_repro.py" in " ".join(order[-1])
    assert "-n" not in order[-1]


def test_rustc_version_env_override_matches_and_invalidates(
    _fake_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VAYREN_RUSTC_VERSION", "rustc 1.98.1 (test-hash)")
    _make_tree(_fake_root, fresh=True)
    assert run_tests.native_fresh() is True
    # Changing the override string must fail-closed immediately.
    monkeypatch.setenv("VAYREN_RUSTC_VERSION", "rustc 1.99.0 (other-hash)")
    assert run_tests.native_fresh() is False


def test_lpt_partition_is_disjoint_complete_and_balanced() -> None:
    files = [f"src/app/tests/test_{i:02d}.py" for i in range(10)]
    weights = {"src/app/tests/test_00.py": 50.0, "src/app/tests/test_01.py": 40.0}
    bins = run_tests._partition_files_lpt(files, 2, weights)
    assert len(bins) == 2
    assert sorted(bins[0] + bins[1]) == files
    assert set(bins[0]).isdisjoint(bins[1])
    # Heaviest two files must land in separate shards.
    assert ("src/app/tests/test_00.py" in bins[0]) != ("src/app/tests/test_00.py" in bins[1])
    assert ("src/app/tests/test_01.py" in bins[0]) != ("src/app/tests/test_01.py" in bins[1])


def test_app_shards_cover_all_files_once_and_keep_latency_on_shard_zero(
    _fake_root: Path,
) -> None:
    app_dir = _fake_root / "src" / "app" / "tests"
    app_dir.mkdir(parents=True, exist_ok=True)
    for i in range(6):
        (app_dir / f"test_mod_{i}.py").write_text("def test_x(): pass\n", encoding="utf-8")
    lat = _fake_root / run_tests.APP_LATENCY_FILES[0]
    lat.write_text("def test_lat(): pass\n", encoding="utf-8")
    s0 = run_tests._build_steps(["src/app/tests"], safe_parallel=True, shard_index=0, shard_total=2)
    s1 = run_tests._build_steps(["src/app/tests"], safe_parallel=True, shard_index=1, shard_total=2)
    s0_files = [p for _, paths, _ in s0 for p in paths]
    s1_files = [p for _, paths, _ in s1 for p in paths]
    expected_all = sorted(f"src/app/tests/{p.name}" for p in app_dir.glob("test_*.py"))
    assert sorted(s0_files + s1_files) == expected_all
    assert set(s0_files).isdisjoint(s1_files)
    assert run_tests.APP_LATENCY_FILES[0] in s0_files
    assert run_tests.APP_LATENCY_FILES[0] not in s1_files


def test_order_lpt_puts_slowest_steps_first() -> None:
    wave = [
        ("fast", ["a"], []),
        ("slow", ["b"], []),
        ("mid", ["c"], []),
    ]
    ordered = run_tests._order_lpt(wave, {"fast": 1.0, "slow": 45.0, "mid": 12.0})
    assert [label for label, _, _ in ordered] == ["slow", "mid", "fast"]
