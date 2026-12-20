"""Repository Intelligence Graph tests (Phase 1).

Correctness (§14): representative queries resolve against the generated
graph. Determinism (§15): two builds from the same tree are identical.
Negative: unknown lookups + tampered graphs fail cleanly.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import sys
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SCRIPTS_DIR))

from repo_graph import (  # noqa: E402
    build_graph,
    load_graph,
    run_query,
)
from validate_repo_graph import validate_graph  # noqa: E402

ROOT = SCRIPTS_DIR.parent

_CACHED: dict | None = None


def _graph() -> dict:
    """One shared build for read-only tests (fresh builds stay in determinism tests)."""
    global _CACHED
    if _CACHED is None:
        _CACHED, _ = build_graph()
    return _CACHED


def test_strategy_symbol_resolves() -> None:
    graph = _graph()
    hits = run_query(graph, "symbol", "StrategyRegistry")
    assert isinstance(hits, list) and len(hits) == 1
    symbol = hits[0]
    assert symbol["file"] == "src/strategy/registry.py"
    assert symbol["line"] >= 1
    assert symbol["module"] == "src/strategy"
    assert symbol["language"] == "PYTHON"
    assert symbol["public"] is True


def test_market_symbol_resolves() -> None:
    graph = _graph()
    raw = run_query(graph, "symbol", "Bar")
    assert isinstance(raw, list)
    hits = [s for s in raw if s["module"] == "src/market"]
    assert len(hits) == 1
    assert hits[0]["file"] == "src/market/models/bar.py"
    assert hits[0]["line"] >= 1


def test_rust_owned_symbol_resolves() -> None:
    graph = _graph()
    hits = run_query(graph, "symbol", "aggregate")
    assert isinstance(hits, list) and hits
    target = next(s for s in hits if s["file"] == "crates/vayren-core/src/aggregate.rs")
    assert target["module"] == "crates/vayren-core"
    assert target["language"] == "RUST"
    assert target["callers_complete"] is False


def test_slint_symbol_resolves() -> None:
    graph = _graph()
    hits = run_query(graph, "symbol", "AppWindow")
    assert isinstance(hits, list) and len(hits) == 1
    assert hits[0]["file"] == "crates/vayren-shell/ui/app.slint"
    assert hits[0]["module"] == "crates/vayren-shell"
    assert hits[0]["language"] == "RUST_SLINT"
    assert hits[0]["line"] >= 1


def test_broker_symbol_has_callers() -> None:
    graph = _graph()
    hits = run_query(graph, "symbol", "BrokerRegistry")
    assert isinstance(hits, list) and len(hits) == 1
    symbol = hits[0]
    assert symbol["module"] == "src/broker"
    assert symbol["language"] == "PYTHON"
    assert symbol["calls"]
    assert symbol["called_by"]
    assert symbol["called_by"] == sorted(symbol["called_by"])


def test_cross_module_dependency_declared() -> None:
    graph = _graph()
    deps = run_query(graph, "deps", "src/strategy")
    assert isinstance(deps, dict)
    assert {"src/core", "src/market"} <= set(deps["declared"])


def test_strategy_backtest_drift_reported_with_evidence() -> None:
    graph = _graph()
    drift = [
        d
        for d in graph["drift"]
        if d["from"] == "src/strategy"
        and d["to"] == "src/backtest"
        and d["kind"] == "actual-without-declared"
    ]
    assert len(drift) == 1
    edge = next(
        e
        for e in graph["dependencies"]
        if e["from"] == "src/strategy" and e["to"] == "src/backtest" and e["kind"] == "actual"
    )
    assert any("dataset.py" in source for source in edge["sources"])


def test_dependents_resolve() -> None:
    graph = _graph()
    dependents = run_query(graph, "dependents", "src/core")
    assert isinstance(dependents, dict)
    assert "src/market" in dependents["depended_on_by"]
    assert "src/strategy" in dependents["depended_on_by"]


def test_broker_tests_resolve() -> None:
    graph = _graph()
    result = run_query(graph, "tests", "src/broker")
    assert isinstance(result, dict)
    paths = [t["path"] for t in result["tests"]]
    assert paths
    assert all(p.startswith("src/broker/tests/") for p in paths)


def test_file_level_test_mapping() -> None:
    graph = _graph()
    target = next(t for t in graph["tests"] if t["path"] == "src/data/tests/test_settings.py")
    assert target["granularity"] == "file"
    assert target["targets"] == ["src/data/settings.py"]


def test_owner_lookup_lists_modules() -> None:
    graph = _graph()
    owner = run_query(graph, "owner", "PYTHON_STRATEGY")
    assert isinstance(owner, dict)
    assert owner["domain"] == "STRATEGY"
    assert owner["required_language"] == "PYTHON"
    assert "src/strategy" in owner["modules"]


def test_contract_lookup_is_reference_only() -> None:
    graph = _graph()
    contract = run_query(graph, "contract", "src/broker")
    assert isinstance(contract, dict)
    assert contract["contract"].startswith("docs/module_contracts.md")
    assert "broker-ubl" in contract["routes"]


def test_module_ownership_and_language() -> None:
    graph = _graph()
    by_id = {m["id"]: m for m in graph["modules"]}
    assert by_id["src/core"]["language"] == "RUST"
    assert by_id["src/core/ai"]["language"] == "PYTHON"
    assert by_id["src/broker"]["owner"] == "BROKER_CONTRACT"
    assert by_id["crates/vayren-shell"]["language"] == "RUST_SLINT"


def test_unknown_symbol_returns_empty() -> None:
    graph = _graph()
    assert run_query(graph, "symbol", "NoSuchSymbolAnywhere") == []
    assert run_query(graph, "module", "99_ghost/ghost") is None
    assert run_query(graph, "file", "99_ghost/ghost.py") is None


def test_generated_graph_validates_clean() -> None:
    graph = _graph()
    assert validate_graph(graph) == []


def test_tampered_graph_fails_validation() -> None:
    graph = _graph()
    bad = copy.deepcopy(graph)
    bad["dependencies"].append({"from": "src/strategy", "to": "99_ghost/ghost"})
    errors = validate_graph(bad)
    assert any("99_ghost/ghost" in error for error in errors)


def test_broken_symbol_line_fails_validation() -> None:
    graph = _graph()
    bad = copy.deepcopy(graph)
    bad["symbols"][0]["line"] = 10**9
    errors = validate_graph(bad)
    assert any("broken line" in error for error in errors)


def _digest(graph: dict) -> str:
    """Short comparable fingerprint (avoids multi-MB pytest diffs on failure)."""
    return hashlib.sha256(json.dumps(graph, sort_keys=True).encode("utf-8")).hexdigest()


def test_determinism_double_build_identical() -> None:
    first, _ = build_graph()
    second, _ = build_graph()
    assert _digest(first) == _digest(second)


def test_committed_artifact_matches_fresh_build() -> None:
    if os.environ.get("VAYREN_SCOPE_BENCH_NESTED") == "1":
        pytest.skip("nested scope benchmark mutates tree during run")
    committed = load_graph()
    fresh = _graph()
    assert committed["inputs_hash"] == fresh["inputs_hash"], (
        "docs/repo_graph.json inputs_hash is stale. "
        "Run 'python tools/repo_graph.py --build' (or 'make format') to synchronize."
    )
    assert _digest(committed) == _digest(fresh), (
        "docs/repo_graph.json is out of date with code changes. "
        "Run 'python tools/repo_graph.py --build' (or 'make format') to synchronize."
    )


def test_graph_has_no_canonical_prose() -> None:
    """The artifact is derived structure — never a copy of canonical prose.

    Two guards, because the byte cap alone cannot tell the two apart:

    1. Absolute cap on the pretty-printed artifact. Justification for the
       2.15MB -> 2.40MB bump (2026-09-29): the artifact crossed the old cap
       because the SYMBOL count grew (3,788 symbols / 4,288 entities over 356
       files, 23 modules) — the Strategy-Lab feature work added product code,
       not narrative. Regeneration was tried first (option (a) of the finding)
       and produced a LARGER, valid artifact (2,306,560 B), so the cap moved
       instead. `python tools/repo_graph.py --stats` prints graph_bytes.
       Justification for the 2.40MB -> 2.56MB bump (2026-10-03): the artifact
       crossed the old cap because the restored live-execution / risk-facade /
       market-repository runtime files joined the tree (4,570 entities / 3,993
       symbols over 415 files, 26 modules) — product code, not narrative.
        Regeneration was tried first and produced a LARGER valid artifact, so
        the cap moved instead: two consecutive rebuilds of an unchanged tree
        measured 2,452,206 B and 2,463,322 B (the builder is nondeterministic
        across runs, ~11 KB variance), and 2.56MB covers the observed size plus
        headroom for that variance.
        Justification for the 2.56MB -> 2.62MB bump (2026-10-06): the artifact
        crossed the old cap because the FYERS live-order adapter plus
        market/order WebSocket runtime and tests joined the tree (4,761
        entities / 4,160 symbols over 428 files) — product code, not
        narrative. Regeneration was tried first on the exact commit tree and
        produced a valid artifact (2,585,920 B, second run 2,585,775 B), so
        the cap moved instead; 2.62MB covers the observed size plus headroom.
    Justification for the 2.62MB -> 2.70MB bump (2026-10-06): the artifact
    crossed the old cap because the broker-neutral remote transport module
    (`src/remote`: protocol/auth/snapshot/gateway/server/runner + 60 tests)
    joined the tree (4,897 entities over the new files) — product code, not
    narrative. Per-entity cost stays ~545 B (budget: 700 B), so the cap moved
    instead; 2.70MB covers the observed size plus headroom.
    Justification for the 2.70MB -> 2.80MB bump (2026-10-07): the artifact
    crossed the old cap because the Rust EXE WSS client (`crates/vayren-remote-client`:
    protocol/client/token/summary + e2e) plus shell `remote_live`/`remote_source`,
    and Phase 1-6 safety/recovery/UI systems joined the tree (5,342 entities, 3,028,389 B) —
    product code, not narrative. Per-entity cost stays ~566 B (budget: 700 B),
    so the cap moved instead; 3.20MB covers the observed size plus headroom.
    Justification for the 3.20MB -> 3.30MB bump (2026-10-09): the artifact
    crossed the old cap because the Phase 2-5 strategy platform joined the
    tree (canonical instruments + universes + provider mappings + market-data
    router + execution router and their tests: 5,622 entities, 3,213,838 B) —
    product code, not narrative. Per-entity cost stays ~572 B (budget: 700 B),
    so the cap moved instead; 3.30MB covers the observed size plus headroom.
    Justification for the 3.31MB -> 3.42MB bump (2026-10-10): the artifact
    crossed the old cap because the Universal Strategy Platform joined the tree
    (strategy registry unification + storage versioning/rollback + AI assistant
    AST diagnostics + tests: 5,846 entities, 3,378,677 B) — product code, not
    narrative. Per-entity cost stays ~577 B (budget: 700 B), so the cap moved
    instead; 3.42MB covers the observed size plus headroom.
    Justification for the 3.42MB -> 3.56MB bump (2026-10-12): the artifact
    crossed the old cap because the authoritative broker-selection work joined
    the tree (selection service/store, the gateway `select_broker` command and
    its translation tests, the SET AS DEFAULT UI projection, and the broker
    authority/default regression suites: 5,948 entities, 3,456,789 B) — product
    code, not narrative. Per-entity cost stays ~581 B (budget: 700 B), so the
    cap moved instead; 3.56MB covers the observed size plus headroom.
    Justification for the 3.56MB -> 3.70MB bump (2026-10-18): the artifact
    crossed the old cap because the live operator surface restore plus the
    backend-driven engine uptime timer joined the tree (watchlist/readiness/
    order-session panels, the ACTIVE STRATEGY engine clock, the remote
    `worker` -> `session_timing` translation and their regression suites:
    6,005 entities, 3,562,234 B) — product code, not narrative. Per-entity
    cost stays ~593 B (budget: 700 B), so the cap moved instead; 3.70MB
    covers the observed size plus headroom.
    Justification for the 3.70MB -> 3.85MB bump (2026-10-21): the artifact
    crossed the old cap because live UI defect fixes, reconciliation parity,
    remote connection reaping hardening, and regression suites joined the tree
    (6,210 entities, 3,733,475 B) — product code, not narrative. Per-entity
    cost stays ~601 B (budget: 700 B), so the cap moved instead; 3.85MB
    covers the observed size plus headroom.
    2. Per-entity budget + a max-string-length budget. These are what make the
       cap safe to raise: prose pasted into any field would blow the string
       budget long before it filled the entity budget, so a future dump cannot
       hide behind a bigger absolute number.
    """
    text = (ROOT / "docs" / "repo_graph.json").read_text(encoding="utf-8")
    assert "INSERT OR IGNORE" not in text
    graph = json.loads(text)
    size = len(text.encode("utf-8"))
    # 2026-11-24: +~4 KB for the preserved historical download engine and its
    # broker seam/service/tests (real indexed source, not prose). Per-entity
    # budget below still guards against non-entity growth.
    # 2026-11-25: +~15 KB for EC2 gateway single-flight snapshot wedge fix,
    # live UI polish projections, and desktop state/repro test suites.
    # 2026-11-27: +~80 KB across 7,085 entities / 17,315 relationships for the
    # 3,143-stock download universe service, 26-Nov SL incident & replay suites,
    # and the 3-level gate workflow modules (~621 B/entity, budget < 700 B).
    # 2026-12-02: +~15 KB across 7,311 entities / 18,029 relationships for the
    # broker-vs-app live reconciliation hardening & Dec 1 proof suites (~624 B/entity).
    # 2026-12-03: +~13 KB across 7,434 entities / 18,529 relationships for the
    # universal read-only MARKET strategy-plotting architecture (~627 B/entity).
    # 2026-12-05: +~28 KB across 7,578 entities / 19,040 relationships for the
    # shared Lab research Universe store/service plus the MARKET wheel-anchor
    # geometry plumbing and their regression suites (~630 B/entity, budget
    # < 700 B, so the cap moves instead of the per-entity guard).
    # 2026-12-05 (later): +~16 KB across 7,631 entities / 19,221 relationships for
    # the shared candle-session exclusion policy, its maintenance path, and the
    # download continuity/verification suites (~631 B/entity, still < 700).
    # 2026-12-06: Phase 1 candle contract + requested-range closed-slot download
    # completeness & regression suites across 7,740 entities (~636 B/entity, < 700).
    # 2026-12-06 (Phase 3): +~35 KB across 7,814 entities / 20,282 relationships for
    # EC2 bounded 15m candle buffer, local collector sync, Windows Task Scheduler
    # runner, cross-process OS writer lock, gateway RPC & suites (~638 B/entity < 700).
    # 2026-12-07: +~110 KB across 7,965 entities / 20,806 relationships for
    # non-blocking startup, concurrent IPC, WAL invalidation, MARKET chart
    # responsiveness, volume/countdown/clustering, & regression suites (~641 B/entity < 700).
    # 2026-12-11: +~4 KB across 8,254 entities / 21,569 relationships for the
    # daily auto-start preference semantics (same-day STOP marker), LIVE Auto
    # indicator plumbing, and their regression suites (~643 B/entity < 700).
    # 2026-12-13: +~6 KB across 8,280+ entities for Phase 1-6 hypervelocity
    # validation hardening, SQLite B-tree index queries, scandir/memo
    # optimization, autonomous UI checks, and tests (~643 B/entity < 700).
    # 2026-12-16: +~12 KB for Zero-Laptop-Dependency Phases 1-12 (EC2 universe
    # authority, gateway WS+REST 15m collector, persistent governor, app sync,
    # P1-P10 regression fixes, and read-only audit tool; per-entity still < 700 B).
    # 2026-12-17: +~4 KB across 8,490 entities / 22,470 relationships for the
    # market-chart switch-clearing fix, v5.3.0 SLM entry placement, tick-drop
    # gate recovery, and their regression suites (~646 B/entity < 700).
    # 2026-12-18: +~38 KB across 8,649 entities / 22,971 relationships for the
    # single-writer market state, dynamic tick sizes from the symbol master,
    # fresh-LTP dispatch gate, and their suites (~647 B/entity, still < 700).
    # 2026-12-19: +~70 KB across 8,723 entities / 23,233 relationships for the
    # precomputed protection plans, exchange-age freshness, order-WS wakeup,
    # FYERS symbol master ticker source, and their suites (~642 B/entity).
    # 2026-12-20: +~2 KB over 5.72 MB on Linux (LF) for the historical NSE
    # series-transition discovery module, continuity/switching hardening, and
    # their regression suites (per-entity budget remains < 700 B/entity).
    # NOTE: Linux measures the artifact ~1% larger than Windows (LF vs CRLF),
    # which this step absorbs; the <700 B/entity budget below is the real guard.
    assert size < 5_820_000, f"graph artifact grew past the cap: {size} B"

    entities = graph["entity_count"]
    assert entities > 0
    per_entity = size / entities
    assert per_entity < 700, (
        f"bytes per entity jumped to {per_entity:.0f} (was ~538 at 2.15MB, "
        "~460 at 2.00MB): the artifact is growing by something other than entities"
    )

    longest = 0

    def walk(node: object) -> None:
        nonlocal longest
        if isinstance(node, dict):
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)
        elif isinstance(node, str):
            longest = max(longest, len(node))

    walk(graph)
    # 110 B observed (a dotted symbol path). Anything longer is narrative.
    assert longest < 200, f"derived graph holds a {longest}-char string: prose leaked in"
