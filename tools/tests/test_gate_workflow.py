"""Contracts and regression tests for VAYREN's 3-level testing & gate workflow."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent.parent
TOOLS_DIR = ROOT / "tools"
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import ast_cache  # noqa: E402
import benchmark  # noqa: E402
import gate_guard  # noqa: E402
import module_check  # noqa: E402
import run_validators  # noqa: E402


def test_runtime_noise_does_not_escalate_fast_check() -> None:
    plan = benchmark.impact_plan(["live/nse_equity_master.json", "src/broker/vocab.py"])
    assert plan["level"] == 2
    assert plan["full_gate"] is False
    assert "src/broker/tests/test_broker_contracts.py" in plan["pytest"]
    test_only = benchmark.impact_plan(["tools/tests/test_router.py"])
    assert test_only["level"] == 1
    assert test_only["pytest"] == ["tools/tests/test_router.py"]


def test_remote_domain_mapped_with_app_consumer() -> None:
    assert "remote" in benchmark.DOMAIN_TESTS
    assert "app" in benchmark.REVERSE_DEPS["remote"]
    plan = benchmark.impact_plan(["src/remote/client.py"])
    assert plan["level"] == 2
    assert "src/remote/tests" in plan["pytest"]


def test_strategy_risk_stoploss_mandates_safety_tests_in_fast_check() -> None:
    for path in (
        "src/strategy/obr_v53.py",
        "src/risk/engine.py",
        "src/execution/runtime/session.py",
        "src/broker/providers/fyers/session_adapter.py",
        "crates/vayren-core/src/order_state.rs",
    ):
        plan = benchmark.impact_plan([path])
        assert plan["safety_escalated"] is True, path
        for req in benchmark.SAFETY_MANDATORY_TESTS:
            assert req in plan["pytest"], f"missing {req} for {path}"
        assert "cargo test -p vayren-core --lib" in plan.get("cargo", []), path


def test_module_check_never_uses_not_slow_marker_and_escalates_safety() -> None:
    for domain in module_check.DOMAIN_TESTS:
        cmd = module_check._pytest_cmd_for_domain(domain, parallel=True, fail_fast=False)
        assert "not slow" not in " ".join(cmd), f"Level 2 module check weakened {domain}: {cmd}"
    plan, _ = module_check.resolve_plan(files=["src/execution/runtime/session.py"])
    assert plan is not None
    assert plan.safety_escalated is True
    assert {"strategy", "risk", "execution"} <= set(plan.domains)
    assert "rust-core" in plan.rust_domains


def test_module_check_isolates_mutators_from_pure_tools_tests() -> None:
    pure = module_check._pure_tools_test_targets()
    mutators = set(module_check._stateful_mutator_targets())
    assert mutators, "expected stateful mutators"
    assert not (mutators & set(pure))


def test_ast_cache_collects_py_without_build_dirs() -> None:
    files = ast_cache.collect_py_files(ROOT)
    assert any(p.name == "ast_cache.py" for p in files)
    assert all("target" not in p.parts and ".git" not in p.parts for p in files)
    cache = ast_cache.AstCache()
    tree = cache.parse(TOOLS_DIR / "ast_cache.py")
    assert tree is not None
    assert cache.source(TOOLS_DIR / "ast_cache.py") is not None


def test_run_validators_covers_all_canonical_checks() -> None:
    names = {name for name, _ in run_validators.VALIDATOR_COMMANDS}
    expected = {
        "structure",
        "imports",
        "ownership",
        "architecture",
        "authority",
        "routes",
        "repo_graph",
        "context",
    }
    assert expected == names


def test_gate_guard_blocks_unstamped_or_modified_worktree(tmp_path: Path) -> None:
    def git(*args: str) -> None:
        proc = subprocess.run(
            ["git", *args], cwd=tmp_path, capture_output=True, text=True, check=True
        )
        assert proc.returncode == 0

    git("init")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "Test")
    tracked = tmp_path / "app.py"
    tracked.write_text("x = 1\n", encoding="utf-8")
    git("add", "app.py")
    git("commit", "-m", "init")

    stamp = tmp_path / ".git" / "vayren_gate_stamp.json"

    # Without stamp -> blocked
    blocked = gate_guard.verify_gate(target="merge", root=tmp_path, stamp_path=stamp)
    assert blocked.ok is False

    # Record stamp -> passes cleanly
    gate_guard.record_gate(duration_s=12.3, root=tmp_path, stamp_path=stamp)
    passed = gate_guard.verify_gate(
        target="deploy", require_clean=True, root=tmp_path, stamp_path=stamp
    )
    assert passed.ok is True

    # Untracked runtime file under live/ does NOT invalidate verified gate
    (tmp_path / "live").mkdir()
    (tmp_path / "live" / "cache.json").write_text("{}", encoding="utf-8")
    still_ok = gate_guard.verify_gate(
        target="deploy", require_clean=True, root=tmp_path, stamp_path=stamp
    )
    assert still_ok.ok is True

    # Editing source invalidates stamp immediately
    tracked.write_text("x = 2\n", encoding="utf-8")
    invalidated = gate_guard.verify_gate(target="merge", root=tmp_path, stamp_path=stamp)
    assert invalidated.ok is False


def test_gate_timing_mark_and_record(tmp_path: Path) -> None:
    import json as _json
    import time as _time

    subprocess.run(["git", "init"], cwd=tmp_path, capture_output=True, check=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=tmp_path,
        capture_output=True,
        check=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test"], cwd=tmp_path, capture_output=True, check=True
    )
    (tmp_path / "app.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.py"], cwd=tmp_path, capture_output=True, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=tmp_path, capture_output=True, check=True)

    start_path = gate_guard.mark_gate_start(root=tmp_path)
    assert start_path.is_file()
    started = gate_guard._read_gate_start(root=tmp_path)
    assert started is not None and started <= _time.monotonic()

    stamp = gate_guard.record_gate(
        started_monotonic=_time.monotonic() - 5.0,
        root=tmp_path,
        stamp_path=tmp_path / ".git" / "vayren_gate_stamp.json",
    )
    payload = _json.loads(stamp.read_text(encoding="utf-8"))
    assert payload["duration_s"] >= 5.0

    timings = (
        (tmp_path / ".git" / gate_guard.TIMINGS_FILENAME).read_text(encoding="utf-8").splitlines()
    )
    assert len(timings) == 1
    entry = _json.loads(timings[0])
    assert entry["status"] == "pass"
    assert entry["duration_s"] >= 5.0
    assert entry["fingerprint"] == payload["fingerprint"]


def _init_git_repo(tmp_path: Path) -> None:
    subprocess.run(["git", "init"], cwd=tmp_path, capture_output=True, check=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=tmp_path,
        capture_output=True,
        check=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test"], cwd=tmp_path, capture_output=True, check=True
    )
    (tmp_path / "app.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.py"], cwd=tmp_path, capture_output=True, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=tmp_path, capture_output=True, check=True)


def _timings(tmp_path: Path) -> list[dict]:
    import json as _json

    path = tmp_path / ".git" / gate_guard.TIMINGS_FILENAME
    if not path.is_file():
        return []
    return [_json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def test_run_check_pass_records_attempt_and_stamp(tmp_path: Path) -> None:
    _init_git_repo(tmp_path)
    import sys as _sys

    rc = gate_guard.run_check(
        [("ok-stage", [_sys.executable, "-c", "print('stage-ok')"])],
        root=tmp_path,
    )
    assert rc == 0
    assert (tmp_path / ".git" / "vayren_gate_stamp.json").is_file()
    entries = _timings(tmp_path)
    assert [e["status"] for e in entries] == ["pass"]
    assert entries[0]["run_id"]
    assert entries[0]["log_path"]


def test_run_check_fail_records_attempt_without_stamp(tmp_path: Path) -> None:
    _init_git_repo(tmp_path)
    import sys as _sys

    rc = gate_guard.run_check(
        [
            ("boom-stage", [_sys.executable, "-c", "import sys; sys.exit(3)"]),
            ("never", [_sys.executable, "-c", "print('unreached')"]),
        ],
        root=tmp_path,
    )
    assert rc == 3
    assert not (tmp_path / ".git" / "vayren_gate_stamp.json").exists()
    entries = _timings(tmp_path)
    assert [e["status"] for e in entries] == ["fail"]
    assert entries[0]["failed_stage"] == "boom-stage"
    assert entries[0]["exit_code"] == 3


def test_run_check_interrupt_records_and_cleans_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _init_git_repo(tmp_path)

    real_popen = gate_guard.subprocess.Popen

    class _FakeProc:
        terminated = False
        killed = False

        def __init__(self, *_args: object, **_kwargs: object) -> None:
            def _lines():
                yield "starting\n"
                raise KeyboardInterrupt

            self.stdout = _lines()

        def wait(self, timeout: float | None = None) -> int:  # noqa: ARG002
            return -15

        def terminate(self) -> None:
            type(self).terminated = True

        def kill(self) -> None:
            type(self).killed = True

    def _factory(*args: object, **kwargs: object):  # type: ignore[no-untyped-def]
        argv = args[0] if args else kwargs.get("args", [])
        if list(argv) == ["ignored"]:  # type: ignore[arg-type]
            return _FakeProc()
        return real_popen(*args, **kwargs)  # type: ignore[operator]

    monkeypatch.setattr(gate_guard.subprocess, "Popen", _factory)
    rc = gate_guard.run_check([("sleep-stage", ["ignored"])], root=tmp_path)
    assert rc == 130
    assert _FakeProc.terminated is True
    entries = _timings(tmp_path)
    assert [e["status"] for e in entries] == ["interrupted"]
    assert entries[0]["exit_code"] == 130
    assert entries[0]["failed_stage"] == "sleep-stage"


def test_run_check_sweeps_incomplete_start(tmp_path: Path) -> None:
    _init_git_repo(tmp_path)
    import json as _json
    import sys as _sys

    stale = tmp_path / ".git" / "vayren_gate_start_deadbeef00.json"
    stale.write_text(
        _json.dumps(
            {
                "run_id": "deadbeef00",
                "monotonic": 0.0,
                "wall": "2026-12-05T00:00:00+00:00",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    rc = gate_guard.run_check(
        [("ok-stage", [_sys.executable, "-c", "print('ok')"])],
        root=tmp_path,
    )
    assert rc == 0
    assert not stale.exists()
    statuses = [(e["status"], e.get("run_id")) for e in _timings(tmp_path)]
    assert ("incomplete", "deadbeef00") in statuses
    assert ("pass", statuses[-1][1]) in statuses


def test_impact_plan_docs_graph_gitignore_mixed_rename_unknown() -> None:
    # Ordinary docs-only: lightweight, never full gate
    docs_only = benchmark.impact_plan(["docs/ai_memory.md"])
    assert docs_only["full_gate"] is False
    assert docs_only["level"] == 0
    assert docs_only["pyright"] == "none"

    # Governance/canonical-input markdown preserves relevant checks
    contracts_doc = benchmark.impact_plan(["docs/module_contracts.md"])
    assert contracts_doc["full_gate"] is False
    assert "python tools/validate_repo_graph.py" in contracts_doc["extra_cmds"]
    readme_doc = benchmark.impact_plan(["src/strategy/README.md"])
    assert "python tools/validate_structure.py" in readme_doc["extra_cmds"]

    # Generated graph-only + docs+graph verify freshness/consistency without full suite
    for sample in (["docs/repo_graph.json"], ["docs/ai_memory.md", "docs/repo_graph.json"]):
        graph_plan = benchmark.impact_plan(sample)
        assert graph_plan["full_gate"] is False
        assert graph_plan["pyright"] == "none"
        assert graph_plan["pytest"] == []
        assert "python tools/validate_repo_graph.py" in graph_plan["extra_cmds"]

    # .gitignore-only: targeted ruff + validators + governance tests (not .lstrip('.') bug)
    gi = benchmark.impact_plan([".gitignore"])
    assert gi["full_gate"] is False
    assert gi["pyright"] == "none"
    assert "ruff check ." in gi["extra_cmds"]
    assert "python tools/run_validators.py" in gi["extra_cmds"]
    assert "tools/tests/test_router.py" in gi["pytest"]

    # Mixed docs + code never skips code tests or safety checks
    mixed_broker = benchmark.impact_plan(["docs/ai_memory.md", "src/broker/vocab.py"])
    assert mixed_broker["full_gate"] is False
    assert mixed_broker["safety_escalated"] is True
    assert "src/broker/tests/test_broker_contracts.py" in mixed_broker["pytest"]
    for req in benchmark.SAFETY_MANDATORY_TESTS:
        assert req in mixed_broker["pytest"]

    mixed_tools = benchmark.impact_plan(["docs/notes.md", "tools/benchmark.py"])
    assert mixed_tools["full_gate"] is False
    assert "tools/tests" in mixed_tools["pytest"]
    assert mixed_tools["pyright"] == "full"

    mixed_test = benchmark.impact_plan(["docs/notes.md", "tools/tests/test_router.py"])
    assert mixed_test["full_gate"] is False
    assert mixed_test["pytest"] == ["tools/tests/test_router.py"]

    # Rename/delete preserves origin domain, reverse deps, safety & validators
    rename_plan = benchmark.impact_plan(["src/strategy/old_rules.py -> docs/old_rules.md"])
    assert rename_plan["full_gate"] is False
    assert rename_plan["level"] == 3
    assert rename_plan["safety_escalated"] is True
    assert "src/execution/tests" in rename_plan["pytest"]
    assert "src/app/tests" in rename_plan["pytest"]
    assert "python tools/validate_routes.py" in rename_plan["extra_cmds"]
    assert rename_plan["pyright"] == "full"

    delete_plan = benchmark.impact_plan(["src/broker/removed_module.py"])
    assert delete_plan["full_gate"] is False
    assert delete_plan["level"] == 3
    assert "src/broker/tests" in delete_plan["pytest"]
    assert "src/app/tests" in delete_plan["pytest"]
    assert "python tools/validate_repo_graph.py" in delete_plan["extra_cmds"]
    assert delete_plan["pyright"] == "full"

    # Unknown path still conservatively escalates to Level 4 full gate
    unknown = benchmark.impact_plan(["mystery/unknown.xyz"])
    assert unknown["full_gate"] is True
    assert unknown["level"] == 4
    assert unknown["pytest"] == ["full suite"]


def test_changed_files_preserves_renames_and_deletes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        if "status" in cmd:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=(
                    "R  src/broker/old.py -> src/broker/new.py\n"
                    " D src/data/gone.py\n"
                    " M .gitignore\n"
                ),
                stderr="",
            )
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout="R100\tsrc/broker/old.py\tsrc/broker/new.py\nD\tsrc/data/gone.py\nM\t.gitignore\n",
            stderr="",
        )

    monkeypatch.setattr(benchmark.subprocess, "run", _fake_run)
    for files in (
        benchmark._changed_files(None),
        benchmark._changed_files(None, staged=True),
        benchmark._changed_files(None, base="main"),
    ):
        assert files == [
            ".gitignore",
            "src/broker/new.py",
            "src/broker/old.py",
            "src/data/gone.py",
        ]


def test_run_validators_shares_scan_and_ast_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    import ast
    import threading

    spy_lock = threading.Lock()
    collect_calls = 0
    read_counts: dict[str, int] = {}
    parse_counts: dict[str, int] = {}
    orig_collect = ast_cache.collect_py_files
    orig_read_text = ast_cache.Path.read_text
    orig_ast_parse = ast_cache.ast.parse

    def spy_collect(root: Path = ast_cache.ROOT) -> list[Path]:
        nonlocal collect_calls
        with spy_lock:
            collect_calls += 1
        return orig_collect(root)

    def spy_read_text(self: Path, *args: object, **kwargs: object) -> str:
        if self.suffix == ".py":
            key = str(self)
            with spy_lock:
                read_counts[key] = read_counts.get(key, 0) + 1
        return orig_read_text(self, *args, **kwargs)  # type: ignore[arg-type]

    def spy_parse(source: str | bytes, *args: object, **kwargs: object) -> ast.AST:
        text = source.decode("utf-8", errors="ignore") if isinstance(source, bytes) else source
        if "class BrokerRegistry" in text:
            with spy_lock:
                parse_counts["BrokerRegistry"] = parse_counts.get("BrokerRegistry", 0) + 1
        return orig_ast_parse(source, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(ast_cache, "collect_py_files", spy_collect)
    monkeypatch.setattr(Path, "read_text", spy_read_text)
    monkeypatch.setattr(ast, "parse", spy_parse)

    shared = ast_cache.AstCache()
    ok, results = run_validators.run_all(cache=shared)
    assert ok is True
    assert len(results) == len(run_validators.VALIDATOR_COMMANDS)
    assert all(r.returncode == 0 for r in results)
    assert collect_calls == 1
    assert parse_counts.get("BrokerRegistry", 0) <= 1
    assert all(count <= 1 for p, count in read_counts.items() if "src" in p)


def test_ast_cache_single_flight_under_concurrent_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time
    from concurrent.futures import ThreadPoolExecutor

    sample = tmp_path / "mod.py"
    sample.write_text("class Example:\n    pass\n", encoding="utf-8")
    orig_read_text = Path.read_text
    reads = 0

    def slow_read_text(self: Path, *args: object, **kwargs: object) -> str:
        nonlocal reads
        if self == sample:
            reads += 1
            time.sleep(0.02)
        return orig_read_text(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "read_text", slow_read_text)
    cache = ast_cache.AstCache()
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: cache.parse(sample), range(4)))
    assert reads == 1
    assert all(tree is not None for tree in results)


def test_rust_remote_and_view_crates_covered_by_impact_plan() -> None:
    remote_plan = benchmark.impact_plan(["crates/vayren-remote-client/src/lib.rs"])
    assert remote_plan["level"] == 2
    assert "cargo check -p vayren-remote-client --all-targets" in remote_plan["cargo_checks"]
    assert "cargo test -p vayren-remote-client" in remote_plan["cargo"]

    view_plan = benchmark.impact_plan(["crates/vayren-market-view/src/lib.rs"])
    assert view_plan["level"] == 2
    assert "cargo check -p vayren-shell --bins --lib" in view_plan["cargo_checks"]
    assert "cargo check -p vayren-market-view --all-targets" in view_plan["cargo_checks"]
    assert "cargo test -p vayren-market-view --lib" in view_plan["cargo"]


def test_non_test_code_changes_include_governance_and_strict_rc(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plan = benchmark.impact_plan(["src/broker/registry.py"])
    assert any(
        cmd.startswith("python tools/run_validators.py --fast")
        for cmd in plan.get("extra_cmds", [])
    )

    # Non-zero pytest return code must NEVER pass even when summary shows passed>0 and failed=0.
    bad_res = module_check.StepResult(
        label="pytest",
        cmd=("pytest",),
        returncode=3,
        elapsed_s=0.1,
        output="1 passed in 0.05s",
        passed_count=1,
        failed_count=0,
    )
    assert module_check._step_ok(bad_res) is False

    monkeypatch.setattr(
        benchmark,
        "_run_step",
        lambda cmd: (0.01, 0, "") if cmd and cmd[0] == "ruff" else (0.05, 3, "1 passed in 0.05s\n"),
    )
    rc = benchmark.run_impact_plan(
        {"level": 1, "reason": "test", "pytest": ["tools/tests/test_router.py"]},
        ["tools/tests/test_router.py"],
    )
    assert rc == 1


def test_autonomous_ui_checks_and_failure_diagnosis(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        benchmark.shutil, "which", lambda name: "slint-viewer" if name == "slint-viewer" else None
    )
    ui_plan = benchmark.impact_plan(["crates/vayren-market-view/ui/market_host.slint"])
    assert any("slint-viewer --check" in c for c in ui_plan.get("extra_cmds", []))

    benchmark._print_failure_diagnosis(
        "ruff check .",
        1,
        "tools/example.py:1:1: F401 unused import",
    )
    out = capsys.readouterr().out
    assert "[DIAGNOSIS]" in out

    render_cmds = " ".join(" ".join(cmd) for _, cmd in benchmark.UI_RENDER_TESTS)
    for required_suite in (
        "render_market",
        "crosshair_pointer",
        "watchlist_keyboard",
        "lab_select",
        "lab_scroll",
        "live_ui_defects_regression",
    ):
        assert required_suite in render_cmds


def test_gate_guard_rejects_tampered_snapshot_and_concurrent_tree_change(
    tmp_path: Path,
) -> None:
    import json as _json
    import os as _os
    import sys as _sys

    _init_git_repo(tmp_path)
    stamp = tmp_path / ".git" / "vayren_gate_stamp.json"
    gate_guard.record_gate(duration_s=5.0, root=tmp_path, stamp_path=stamp)
    data = _json.loads(stamp.read_text(encoding="utf-8"))
    assert data["schema_version"] == 2
    assert data["snapshot_digest"]

    # Tampering with immutable snapshot fields must fail verification
    _os.chmod(stamp, 0o644)
    tampered = dict(data)
    tampered["clean_at_pass"] = False
    stamp.write_text(_json.dumps(tampered) + "\n", encoding="utf-8")
    blocked = gate_guard.verify_gate(target="merge", root=tmp_path, stamp_path=stamp)
    assert blocked.ok is False
    assert "digest" in blocked.reason.lower()

    # Concurrent source change during run_check must FAIL without recording stamp
    stamp.unlink(missing_ok=True)
    edit_code = "from pathlib import Path; Path('app.py').write_text('x = 99\\n', encoding='utf-8')"
    rc = gate_guard.run_check(
        [("mutate-mid-gate", [_sys.executable, "-c", edit_code])],
        root=tmp_path,
    )
    assert rc == 1
    assert not stamp.exists()
    entries = _timings(tmp_path)
    assert any(e.get("failed_stage") == "concurrent-tree-change" for e in entries)

    # Concurrent change-AND-restore (even restoring mtime/utime!) must STILL fail closed
    restore_script = (
        "import os, time; from pathlib import Path; "
        "p = Path('app.py'); orig = p.read_bytes(); st = p.stat(); "
        "p.write_text('x = 777\\n', encoding='utf-8'); time.sleep(0.08); "
        "p.write_bytes(orig); os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns))"
    )
    rc2 = gate_guard.run_check(
        [("change-and-restore", [_sys.executable, "-c", restore_script])],
        root=tmp_path,
    )
    assert rc2 == 1
    assert not stamp.exists()

    for noise in (
        ".repo_index/state.json",
        "./.repo_index/exec/abc.json",
        ".pytest_cache/v/cache/nodeids",
        ".ruff_cache/0.1/cache",
        "src/core/__pycache__/event.cpython-311.pyc",
        "crates/target/debug/lib.d",
    ):
        assert gate_guard.is_runtime_noise(noise) is True, noise
    for source_path in (".gitignore", "src/broker/registry.py", "tools/gate_guard.py"):
        assert gate_guard.is_runtime_noise(source_path) is False, source_path


def test_impact_concurrent_edit_dll_freshness_and_docs_rules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    snapshots = iter(
        [
            (("tools/tests/test_router.py", "aaa", 1, 10),),
            (("tools/tests/test_router.py", "bbb", 2, 10),),
        ]
    )
    monkeypatch.setattr(benchmark, "_impact_inputs_snapshot", lambda _files: next(snapshots))
    monkeypatch.setattr(benchmark, "_run_step", lambda _cmd: (0.01, 0, "1 passed in 0.01s\n"))
    rc = benchmark.run_impact_plan(
        {"level": 1, "reason": "test", "pytest": ["tools/tests/test_router.py"]},
        ["tools/tests/test_router.py"],
    )
    assert rc == 1

    # Change-and-restore mid-impact (same content + restored mtime) must FAIL via watcher
    import os as _os
    import time as _time

    tdir = tmp_path / "tools" / "tests"
    tdir.mkdir(parents=True)
    target = tdir / "test_sample.py"
    target.write_text("x = 1\n", encoding="utf-8")
    rel = "tools/tests/test_sample.py"
    orig = target.read_bytes()
    orig_st = target.stat()
    monkeypatch.setattr(benchmark, "ROOT", tmp_path)
    monkeypatch.setattr(
        benchmark,
        "_impact_inputs_snapshot",
        lambda _files: ((rel, "h", orig_st.st_mtime_ns, len(orig)),),
    )

    def _mutate_and_restore(_cmd: list[str]) -> tuple[float, int, str]:
        target.write_text("x = 99999\n", encoding="utf-8")
        _time.sleep(0.08)
        target.write_bytes(orig)
        _os.utime(target, ns=(orig_st.st_atime_ns, orig_st.st_mtime_ns))
        return (0.08, 0, "1 passed in 0.01s\n")

    monkeypatch.setattr(benchmark, "_run_step", _mutate_and_restore)
    rc_cr = benchmark.run_impact_plan(
        {"level": 1, "reason": "test", "pytest": [rel]},
        [rel],
    )
    assert rc_cr == 1
    monkeypatch.undo()

    # Stale native DLL triggers build_rust.py --core-only before pytest
    import run_tests

    calls: list[list[str]] = []
    states = iter([False, True])
    monkeypatch.setattr(run_tests, "native_fresh", lambda **_kwargs: next(states))
    monkeypatch.setattr(
        benchmark,
        "_run_step",
        lambda cmd: calls.append(list(cmd)) or (0.02, 0, ""),
    )
    ok, _ = benchmark._ensure_native_core_for_pytest(
        ["crates/vayren-core/src/lib.rs"], {"cargo": ["cargo test -p vayren-core --lib"]}
    )
    assert ok is True
    assert any("build_rust.py" in " ".join(c) and "--core-only" in c for c in calls)

    # Docs rules allow localized `impact --run` while preserving `make check` triggers
    ai_entry = (benchmark.ROOT / "AI_ENTRY.md").read_text(encoding="utf-8")
    agents_md = (benchmark.ROOT / "AGENTS.md").read_text(encoding="utf-8")
    assert "benchmark.py impact --run" in ai_entry
    assert "do NOT run full `make check`" in ai_entry
    assert "har localized task par `make check` mat chalao" in agents_md.lower()

    # Single-command context_engine --brief provides ownership + files + verify command
    import context_engine

    routes = context_engine.load_routes()
    pkt, _ = context_engine.build_packet(
        "data download throttling settings",
        routes,
        level="L1",
        use_cache=False,
    )
    brief = context_engine.render_brief(pkt, routes=routes)
    assert "ROUTE: download-config" in brief
    assert "OWNERSHIP:" in brief
    assert "PRIMARY_FILES:" in brief
    assert "python tools/benchmark.py impact --run" in brief
    unk_pkt, _ = context_engine.build_packet("blargh xyzzy", routes, level="L1", use_cache=False)
    assert "UNKNOWN" in context_engine.render_brief(unk_pkt, routes=routes)
    # Explicit file path works via --brief CLI with exit 0 even when task_routes lacks an alias
    assert (
        context_engine.main(["--task", "Add format_frame_tag in src/remote/protocol.py", "--brief"])
        == 0
    )
    assert context_engine.main(["--task", "blargh xyzzy", "--brief"]) == 2


def test_ci_plan_preserves_full_gates_and_scopes_branch_workloads() -> None:
    # Main, release tags, pull_request, Level-4 configs, and non-green parents force full mode.
    for kw in (
        {"event_name": "push", "ref": "refs/heads/main", "files_override": ["README.md"]},
        {"event_name": "push", "ref": "refs/tags/v1.41.0", "files_override": ["README.md"]},
        {
            "event_name": "pull_request",
            "ref": "refs/pull/99/merge",
            "files_override": ["README.md"],
        },
        {
            "event_name": "push",
            "ref": "refs/heads/feat/x",
            "before_green": True,
            "files_override": [".github/workflows/ci.yml"],
        },
        {
            "event_name": "push",
            "ref": "refs/heads/feat/x",
            "before_green": False,
            "before_sha": "abc1234",
            "files_override": None,
        },
    ):
        plan = benchmark.ci_plan(**kw)  # type: ignore[arg-type]
        assert plan["is_full_mode"] == "true", kw
        assert plan["run_rust_views"] == "true"
        assert plan["run_rust_shell"] == "true"
        assert plan["run_build_test"] == "true"

    # Docs-only branch push skips Rust & Python builds while still running gate.
    docs = benchmark.ci_plan(
        event_name="push",
        ref="refs/heads/feat/x",
        before_green=True,
        files_override=["README.md"],
    )
    assert docs["is_full_mode"] == "false"
    assert docs["mode_label"] == "docs-only"
    assert docs["run_rust_core"] == "false"
    assert docs["need_core_dll"] == "false"

    # Python non-safety push runs core shard + cached DLL + file pyright; skips Rust builds.
    py_only = benchmark.ci_plan(
        event_name="push",
        ref="refs/heads/feat/x",
        before_green=True,
        files_override=["src/core/ai/boundary.py"],
    )
    assert py_only["mode_label"] == "python-only"
    assert py_only["run_quality"] == "true"
    assert py_only["pyright_mode"] == "files"
    assert py_only["run_py_strategy"] == "true"
    assert py_only["run_rust_core"] == "false"
    assert py_only["run_rust_views"] == "false"
    assert py_only["run_rust_shell"] == "false"

    # Safety-critical Python push runs mandatory risk/execution/strategy suites + vayren-core.
    safety = benchmark.ci_plan(
        event_name="push",
        ref="refs/heads/feat/x",
        before_green=True,
        files_override=["src/broker/registry.py"],
    )
    assert safety["mode_label"] == "safety-critical"
    assert safety["run_rust_core"] == "true"
    assert "-p vayren-core" in safety["rust_core_pkgs"]
    assert safety["run_py_execution"] == "true"
    assert safety["run_py_broker_remote"] == "true"
    assert safety["run_py_strategy"] == "true"

    # Localized Slint change builds only touched view + shell lib/check without untouched views.
    slint = benchmark.ci_plan(
        event_name="push",
        ref="refs/heads/feat/x",
        before_green=True,
        files_override=["crates/vayren-system-view/ui/system_host.slint"],
    )
    assert slint["mode_label"] == "slint-only"
    assert slint["rust_views_args"] == "-p vayren-system-view --lib"
    assert slint["run_rust_shell"] == "true"
    assert slint["run_build_test"] == "false"

    # Every --only partition emitted by ci_plan must be a valid run_tests.PARTS entry.
    import run_tests

    full = benchmark.ci_plan(event_name="push", ref="refs/heads/main", files_override=["README.md"])
    for key in (
        "build_test_only",
        "py_strategy_only",
        "py_execution_only",
        "py_broker_remote_only",
    ):
        for part in full[key].split():
            assert part in run_tests.PARTS, (key, part)
    assert benchmark._PY_PARTS_SET.issubset(run_tests.PARTS)


def test_execute_impact_body_handles_none_and_mutating_watcher(tmp_path: Path) -> None:
    """Regression test for watcher=None (ty missing-attribute finding) and mid-run mutation."""
    sample = tmp_path / "doc.md"
    sample.write_text("ok\n", encoding="utf-8")
    snap = benchmark._impact_inputs_snapshot([])

    rc_none = benchmark._execute_impact_body(
        {"pyright": "none", "extra_cmds": [], "pytest": [], "cargo": [], "cargo_checks": []},
        [],
        fail_fast=False,
        start=0.0,
        _abort_on_fail=lambda: 1,
        pre_snapshot=snap,
        overall_ok=True,
        watcher=None,
    )
    assert rc_none == 0

    class _MutatingWatcher:
        def __init__(self) -> None:
            self.stopped = False

        def stop(self) -> bool:
            self.stopped = True
            return True

    mw = _MutatingWatcher()
    rc_mut = benchmark._execute_impact_body(
        {"pyright": "none", "extra_cmds": [], "pytest": [], "cargo": [], "cargo_checks": []},
        [],
        fail_fast=False,
        start=0.0,
        _abort_on_fail=lambda: 1,
        pre_snapshot=snap,
        overall_ok=True,
        watcher=mw,
    )
    assert mw.stopped is True
    assert rc_mut == 1


def test_doctor_report_bottlenecks_recovery_and_escalation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    orig_which = benchmark.shutil.which
    monkeypatch.setattr(
        benchmark.shutil,
        "which",
        lambda name: None if name == "uv" else orig_which(name),
    )
    rep = benchmark._doctor_report(["Cargo.toml"])
    assert rep["shell_suite"]["ok"] is True  # type: ignore[index]
    assert "uv" in rep["missing_tool_recovery"]  # type: ignore[operator]
    assert any("uv missing" in b for b in rep["bottlenecks"])  # type: ignore[attr-defined]
    assert rep["escalation"]["full_gate_required"] is True  # type: ignore[index]
    assert rep["escalation"]["recommended_cmd"] == "python tools/gate_guard.py --run-check"  # type: ignore[index]

    scoped = benchmark._doctor_report(["README.md"])
    assert scoped["escalation"]["full_gate_required"] is False  # type: ignore[index]
    assert scoped["escalation"]["recommended_cmd"] == "python tools/benchmark.py impact --run"  # type: ignore[index]


def test_doctor_extended_diagnostics_and_safe_prune(tmp_path: Path) -> None:
    import json as _json

    # Build isolated fake target incremental dirs + repeated-failure gate timings.
    fake_dbg = tmp_path / "target" / "debug" / "incremental" / "crate_a-1"
    fake_dbg.mkdir(parents=True)
    (fake_dbg / "blob.bin").write_bytes(b"x" * 1024)
    for idx in (2, 3):
        (tmp_path / "target" / "debug" / "incremental" / f"crate_a-{idx}").mkdir(parents=True)
    assert benchmark._stale_incremental_groups(tmp_path / "target" / "debug" / "incremental") == 1
    freed = benchmark._prune_incremental_caches(tmp_path)
    assert "debug_freed_mb" in freed
    assert not (tmp_path / "target" / "debug" / "incremental").exists()

    _init_git_repo(tmp_path)
    timings = tmp_path / ".git" / gate_guard.TIMINGS_FILENAME
    rows = [
        {"status": "pass", "duration_s": 10.0, "fingerprint": "aaa"},
        {"status": "pass", "duration_s": 10.0, "fingerprint": "aaa"},
        {"status": "pass", "duration_s": 20.0, "fingerprint": "bbb"},
        {"status": "fail", "duration_s": 5.0, "failed_stage": "pytest", "fingerprint": "ccc"},
        {"status": "fail", "duration_s": 5.0, "failed_stage": "pytest", "fingerprint": "ddd"},
    ]
    timings.write_text("\n".join(_json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    hist = benchmark._analyze_gate_history(tmp_path)
    assert hist["duplicate_runs"] == 1
    assert hist["repeated_failed_stages"] == ["pytest"]
    assert hist["regression"] is True

    rep = benchmark._doctor_report(["README.md"])
    assert "rust_lld" in rep and "sccache" in rep and "ram_total_gb" in rep


def test_preflight_missing_tools_and_ci_app_shard_2(monkeypatch: pytest.MonkeyPatch) -> None:
    orig_which = benchmark.shutil.which
    monkeypatch.setattr(
        benchmark.shutil, "which", lambda name: None if name == "ruff" else orig_which(name)
    )
    missing = benchmark._preflight_missing_tools({"pyright": "none"}, ["tools/benchmark.py"])
    assert any("ruff" in m and "recovery:" in m for m in missing)

    full = benchmark.ci_plan(event_name="push", ref="refs/heads/main", force_full=True)
    assert full["run_app_shard_2"] == "true"
    scoped_app = benchmark.ci_plan(
        event_name="push",
        ref="refs/heads/hypervelocity/test",
        before_green=True,
        files_override=["src/app/headless.py"],
    )
    assert scoped_app["run_app_shard_2"] == "true"
    scoped_docs = benchmark.ci_plan(
        event_name="push",
        ref="refs/heads/hypervelocity/test",
        before_green=True,
        files_override=["README.md"],
    )
    assert scoped_docs["run_app_shard_2"] == "false"
