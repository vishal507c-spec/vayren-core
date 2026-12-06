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
