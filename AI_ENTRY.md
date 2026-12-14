# AI_ENTRY — Start Here (only file you must read first)

> VAYREN = native trading platform: Rust+Slint UI (`crates/vayren-shell`) served by a
> headless Python backend (`src/app/headless.py`) over newline-delimited JSON.
> This file routes you to the right module in under a minute. Detail lives ONLY
> in the linked canonical source — never duplicated here.
>
> Machine routing (exact files, no search): `python tools/route.py --task "<task>"`
> (index: `docs/task_routes.json`, self-validated by `tools/validate_routes.py`).
> Execution handoff (packet + plan + safety): `python tools/context_engine.py --task "<task>"`.

## 1. Language map (canonical ownership — machine mirror: `docs/ownership_policy.json`)

```text
Rust        → Core, Performance, Market/Data, Indicators, Numerical, Risk, Execution, Backtesting
Python      → Strategy, AI/ML, Research, Experimentation, Model workflows
Rust+Slint  → Native UI
Everything else → DENIED (arch gate FAILs new languages)
```

Fixed rules (no exceptions without an explicit architecture change):

```text
1. Language/ownership architecture is fixed.
2. Rust-owned kaam Python mein nahi, Python-owned kaam Rust mein nahi.
3. Native UI sirf Rust + Slint.
4. New language/ownership bina explicit architecture change ke allowed nahi.
```

## 2. Domain routing (TASK → MODULE → LANG → START HERE → CHECK)

```text
app composition   → src/app                  → Py → app/headless.py                     → (unwired; broker_selection_service live)
core bus/registry → rust event_bus/registry  → Rs → crates/vayren-core/src/event_bus.rs → cargo test -p vayren-core --lib
AI guardrails     → src/core/ai              → Py → core/ai/boundary.py                → (import-debt; advisory only)
native loader     → src/core/native          → Py → core/native/loader.py              → via bridges
event vocab       → core.Event / market.Bar  → Py → market/models/bar.py               → importable shapes
provider SDKs     → src/data/provider        → Py → data/provider/contract.py          → src/data/tests
download config   → settings/throttle        → Py → data/settings.py                   → src/data/tests
download flow     → rust download(_engine)   → Rs → data/native_download.py (bridge)   → cargo test (unwired driver)
market store      → rust market/aggregate    → Rs → market/native_aggregate.py         → cargo test (unwired driver)
backtest          → rust backtest*           → Rs → backtest/native_metrics.py         → cargo test (unwired driver)
risk              → rust risk_engine/kill_sw → Rs → risk/native_engine.py              → cargo test (unwired driver)
execution         → rust execution*          → Rs → execution/native_execution.py      → cargo test (unwired driver)
order lifecycle   → rust order_state           → Rs → crates/vayren-core/src/order_state.rs (+ execution/native_order_state.py bridge) → cargo test + parity
execution AI      → adaptive/regime/ml       → Py → execution/adaptive/                → advisory only, importable
strategy          → src/strategy             → Py → strategy/runtime.py, registry.py   → contracts §5.6 (package-entry debt)
broker UBL        → src/broker               → Py → broker/registry.py                 → broker/tests (healthiest domain)
UI screens        → crates/vayren-shell+views→ Rs+Slint → shell/src/market.rs + ui/    → cargo test (tokens: ui/palette.slint)
tooling           → tools/                   → Py → tools/validate_*.py              → tools/tests
```

Boundaries (machine-enforced): allowed deps `tools/validate_imports.py`
(`DOMAIN_DEPS`); SDK/network only in `src/data/provider/`, `src/broker/providers/`;
bridges = marshal→delegate→return (`*/native_*.py` only may import `core.native`).

## 3. Fast Speed Protocol (3–6 Turn Target)

```text
1. One-Shot Context (5s): If files are already known, read ONLY target + test slices directly in Turn 1; otherwise run ONE `python tools/context_engine.py --task "<task>" --brief` (route, ownership verdict, snippets & tests in <0.4s — do NOT also read architecture/contracts/retention/Makefile for localized edits).
2. Direct Surgical Edit (Turn 2): Apply source + test edits together in parallel (`docs/ai_memory.md` update is optional for trivial localized fixes; if updated, include it in the same edit batch BEFORE verification).
3. Language & Safety: Obey §1 ownership (`docs/ownership_policy.json`). Skip manual `forensics`/`route`/duplicate `ruff`/`pyright`/`repo_graph` commands before verification.
4. Single Verification Command: Run `python tools/benchmark.py impact --run` ONCE cleanly (auto-syncs drifted `docs/repo_graph.json` and runs ruff + scoped pyright + governance + DLL freshness + tests + safety escalation + Slint UI checks).
5. Full Gate (ONLY when required): `make check` strictly for Level 4 (`full gate required: True`) config/build changes, cross-layer/public-API changes, release, deploy, or main merge (`verify_gate`). Ordinary localized tasks do NOT run full `make check`.
```

## 4. Binding rules (detail: `AGENTS.md`; ownership: AI_ENTRY.md §1; policy: `docs/*.json`)

```text
1. One responsibility = one owner = one language (duplicates forbidden).
2. Cross-module: public surface + bus/bridge only; no internals, no `import *`, no relative cross-module.
3. Rust-owned logic never reimplemented in Python (bridges delegate, no rule tables).
4. PYTHON-owned domains (strategy/AI/research/providers) never migrated for performance.
5. No mock/sample trading logic, no TODOs, no dead code, no secrets in code/logs/events.
6. New file in Rust-owned domain without retention entry → validator FAIL. New language → gate FAIL.
```

## 5. New code order (new behavior → new module, never expand old ones)

```text
MODEL (models/file.py) → EVENT (events/file.py) → SERVICE (services/file.py) → TEST (tests/test_file.py)
```
File/type/model/event standards live in `AGENTS.md` only (not repeated here).

## 6. Validate (`make check` = rust + lint + format + typecheck + test + validators)

```text
make fast               # localized task gate (impact --run + auto safety escalation)
pytest <module>/tests   # fast inner loop while iterating
make check              # full gate (Level 4 config/build, public API, release, deploy, merge to main)
python tools/forensics/__main__.py report --name "..."   # LAST command of a task
```

State: `docs/ai_memory.md` (current only, archive in `docs/archive/ai_memory_history.md`).
Contracts: `docs/module_contracts.md`. Events: `docs/event_catalog.md`. Map/layers: `docs/architecture.md`.
