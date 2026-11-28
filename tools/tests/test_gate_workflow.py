"""Contracts and regression tests for VAYREN's 3-level testing & gate workflow."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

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
