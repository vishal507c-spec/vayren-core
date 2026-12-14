# AGENTS.md — AI Agent ke Liye Rules

> **AI-FIRST:** `AI_ENTRY.md → module → code` (startup: entry + current `docs/ai_memory.md` only).
> Full rules live below; canonical docs are linked from the entry — read a doc only when the entry routes you there.

**Owns:** AI workflow, coding standards, naming, forbidden, validation. **Not owns:** Language ownership → `AI_ENTRY.md` §1 (machine: `docs/ownership_policy.json`); detailed boundaries/events/contracts/state → `docs/architecture.md`, `module_contracts.md`, `event_catalog.md`, `ai_memory.md`.
**When to read:** ALWAYS first, before any code change. **Related:** `AI_ENTRY.md` (entry + language map), `docs/` (contracts/state).

## Localized Fast Start (Pehle Read Overhead Band Karo)

**Localized task (file ya module known):** Turn 1 mein **SEEDHA sirf target + test file slices padho** — `AI_ENTRY.md`, `docs/ownership_policy.json`, `docs/architecture.md`, `module_contracts.md`, ya `Makefile` mat padho. Quick ownership map:
- Python-owned (`PYTHON`): `src/strategy/`, `src/broker/`, `src/core/ai/`, `src/data/provider/`, `src/app/`, `src/remote/`, `src/execution/adaptive/`
- Rust+Slint (`RUST`/`SLINT`): `crates/*`, `*.slint`, plus bridge-only `src/data/settings.py`, `src/market/`, `src/backtest/`, `src/risk/`, `src/execution/` (non-adaptive)
- Tests (`TEST`): `*/tests/`

Jab files unknown hon tabhi ONE call `python tools/context_engine.py --task "<task>" --brief` chalao (`<0.4s` route + ownership + tails). Full `AI_ENTRY.md`/`docs/*` sirf cross-layer architecture design ke liye padho.

Behavioral/architectural milestones par hi `docs/ai_memory.md` update karo (ordinary localized fixes par skip karo).

**Standards (consolidated):** Legacy `project_rules`/`coding_standards`/`naming_conventions`/`roadmap` docs → ye file + `docs/architecture.md` mein merge ho chuke hain. Detail neeche.

## Repository Structure

Numbered chapters = **development story order** (numbers organizational hain, strict dependency nahi):

```
src/app/       app/        composition (headless backend + services)   depends on: all domains (partly unwired — see ai_memory.md)
src/core/      core/       Event marker, AI guardrails, native loader  depends on: stdlib only
src/data/      data/       provider SDK boundary, settings, bridge     depends on: core, broker
src/market/    market/     Bar vocabulary + native bridges             depends on: core
src/strategy/  strategy/   registry, runtime, research, lab        depends on: core, market
src/backtest/  backtest/   native bridges only (Rust owns engine)  depends on: — (via FFI)
src/risk/      risk/       native bridges only (Rust owns engine)      depends on: — (via FFI)
src/execution/ execution/  AI-adjacent logic + bridges (Rust owns core)  depends on: — (via FFI)
src/broker/    broker/     registry, selection, vocab (UBL)            depends on: stdlib only
crates/        kernels (vayren-core, std-only) + Slint shell       depends on: std / Slint
docs/      (docs) knowledge — ai_memory.md active, current state only
```

Aage ke modules: `strategy, backtest, risk, execution, portfolio` (phir `scanner, indicator, drawing, replay, workspace, plugin`).

## Architecture Rules

- **Event-driven only (target wiring).** Modules talk via public surface + bridge/snapshot only — direct internal calls forbidden. (Python bus subscription is future rewire; current mechanism status: `ai_memory.md`.)
- **Single composition root.** `src/app` (+ Rust shell) owns wiring. UI layers never touch bus/SQL/loading.
- **One module = one responsibility.** Naya feature = naya module. Purana kabhi expand nahi hota.
- **No circular dependencies.** Import hamesha numbering ke neeche ki taraf.
- **Layers alag-alag:** UI mein SQL nahi, loader mein drawing nahi, UI mein business logic nahi.
- **No placeholder code. No mock logic. No sample trading logic.**

## Import Rules

```python
# ✅ SAHI
from core.event_bus import EventBus
from core.events import AppStarted
from market import Bar, MarketDataLoader, LoadSymbol, DataLoaded
from chart import ChartEngine, ChartWindow, ChartModel, ChartReady
from .services.order_manager import OrderManager  # apne module ke andar

# (event-bus/loader/chart rows = target-wiring vocabulary; current live names:
#  core.Event, market.Bar, broker.* UBL, strategy.* — see AI_ENTRY routing)
# ❌ GALAT
from market.database.sqlite import SqliteCandleDatabase  # market ke andar ki cheez, bahar se nahi
from ..market import Bar  # relative cross-module
from chart import *  # star import
```

## Naming Conventions

| Cheez | Rule | Example |
|---|---|---|
| Chapters | Numbered, lower_snake | `00_app`, `04_chart` |
| Packages/files | snake_case, singular | `market/`, `candle_repository.py` |
| Classes | PascalCase | `CandleChartWidget` |
| Events | Past tense, PascalCase | `DataLoaded`, `ChartReady` |
| Requests | Imperative, PascalCase | `LoadSymbol` |
| Handlers | `on_<event>` | `on_load_symbol` |

> Detail: `on_<event>` → bootstrap subscribe karta hai, seedha call kabhi nahi. `set_model(model)` → widget ko data milta hai, bus nahi. Layers ke naam = ek kaam: `database` SQL, `repository` rows→Bar, `loader` event, `engine` model, `renderer` painting, `widgets` viewport, `windows` host.

## Standards — Code Kaise Likhna Hai (Consolidated from 90_brain)

**Tools:** Python 3.11+, `ruff format` (100 cols, double quotes), `ruff check` (rules `E,F,I,N,W,UP,B,SIM,ARG,C4,T10`), `pyright` 0 errors, `make check` = gate (lint+format+typecheck+test+validators) — pass hone se pehle merge nahi.

**Structure:**
```
NN_chapter/chapter/           # package, __init__.py public API
    models/ | events/ | database/ | repository/ | loader/ | engine/ | renderer/ | widgets/ | windows/
    tests/test_*.py           # har module ke saath, har naye file ka test chahiye
```
- Chapter folder mein `__init__.py` nahi. Tests `NN_name/name/tests/test_x.py`. Har public function mein type hints, har model/event frozen dataclass (immutable).

**Classes:** One responsibility (docstring mein 2 verbs → split), constructor injection (dependencies bahar se), frozen dataclass for models/events.

**UI Rules:**
```
Widgets: model lete hain, EventBus/SQL/loading kabhi nahi
Painting: sirf renderer mein, event handler mein nahi
Windows: terminal event publish kar sakte hain, subscribe sirf bootstrap mein
Business logic kabhi UI mein nahi
```

**Events:** Frozen dataclass `Event` base se, payload sirf data (strings, numbers, tuples of models) — kabhi connection/widget/callable nahi. Module ko kaam karwana → event bhejo.

**Error Handling:** Bus handler fail → log, app chalta rahe. Services → log+return, UI mein raise nahi. Database contract toota → raise. Loader raise ko log mein badalta hai.

**Black List (mana hai):**
```
from x import *  ❌
from ..market import ...  ❌ (relative cross-module)
from market.database import ...  ❌ (dusre module ka internal)
TODO/FIXME / dead code / mock logic / sample trading logic  ❌
```

**One Module = One Responsibility:** Naya kaam → naya module (`05_strategy`...), purana expand nahi. Trading logic chart mein nahi, market sirf store, chart sirf dikhata hai. Har public class ka ek clear kaam + docstring.

## Workflow — 3–6 Turn Direct Execution Protocol

```
□ 1. One-Shot Context (Turn 1): Target + test slices seedha padho (`Read` / `read_file`), ya file unknown ho to `python tools/context_engine.py --task "<task>" --brief`. Chhote localized tasks par `update_focus`/`update_steps` calls skip karo.
□ 2. Direct Parallel Edit (Turn 2): Target + test edits saath mein lagao; PEP8/ruff formatting match karo (top-level defs ke beech 2 blank lines, double quotes, sorted imports, <=100 cols) taaki first pass green ho.
□ 3. Single Verification Command (Turn 3): `python tools/benchmark.py impact --run` (ya `make fast`) — ye auto `docs/repo_graph.json` sync + ruff + pyright + scoped governance + DLL freshness + tests + safety escalation + Slint UI check karta hai.
□ 4. Finish Cleanly (No Redundant Ceremony): `impact --run` PASS dikhaye toh uske baad extra `git status`, `git diff`, file re-reads, `ruff`, `pyright`, `pytest`, ya `forensics` mat chalao.
□ 5. Full `make check` (`python tools/gate_guard.py --run-check`) SIRF Level 4 (`full gate required: True`) config/build changes, public-API/cross-layer merges, release, deploy, ya `main` merge par chalao.
```

## Language & Migration — Ownership Reference (Invisible Feature-Driven)

**Naya code banate waqt pucho:**
```
1. Kya bana raha hu? 2. Kaunsi responsibility? 3. Kaunsa domain? 4. Kaunsi language?
→ Core/Perf/Market/Data/Indicator/Risk/Execution/Backtest → Rust
→ Strategy/AI/Research → Python
→ Native UI → Rust+Slint
```
**Core rule (per `AI_ENTRY.md` §1 fixed rules + language map):**
```
NEW FEATURE → target language mein implement
  → directly related legacy slice identify karo
  → usi feature mein quietly migrate (smallest useful slice)
  → integrate → test → validate → finish
```
- **Invisible:** Feature request hi migration ka context hai — 5 sawal (legacy hai? safely move? directly related? scope bina badhaye? behavior preserve?) → YES toh migrate karo.
- **Unrelated mat chhuno:** Sirf feature se directly required/blocking/adjacent code. Koi repo-wide rewrite nahi.
- **No migration debt:** Naya feature kabhi legacy mein mat banao jab target already defined hai.
- No big-bang, no new language bina approval. Detail: `AI_ENTRY.md` §1 (fixed rules + language map).

## Language Enforcement — Machine-Checked (NO silent skip)

Migration rules sirf instructions nahi — `make check` / CI mein **hard gate** se enforce hote hain:

- **Policy:** `docs/ownership_policy.json` = machine-readable mapping (`file → domain → required language`). Pehle-match order mein evaluate hota hai. Naya rule add karo toh specific paths general parent se PEHLE rakho.
- **Validator:** `python tools/validate_language_ownership.py` — Rust-owned domain mein har Python file ko `docs/language_retention.json` mein per-file entry chahiye (state + reason + migration_target + migration_condition). Bina entry = **HARD FAIL**, chahe file baseline mein ho.
- **Baseline = history only:** `docs/language_baseline.json` ko validator kabhi read nahi karta. Baseline mein hona koi exemption nahi deta.
- **States:** `MIGRATED` (file gayab honi chahiye) / `MIGRATION_REQUIRED` (active legacy, touch par migrate) / `TEMPORARILY_RETAINED` (justified, tracked) / `EXEMPT_WITH_JUSTIFICATION` (permanent, proof ke saath). Blanket domain-level exemption ka koi effect nahi.
- **Feature flow:** Rust-owned file ko touch karo → usi feature mein related slice migrate karo → retention entry update karo → `validate_language_ownership.py` PASS hona chahiye. Sirf tests pass hona enough nahi.
- **"Smallest useful slice" = minimum migration scope, migration skip karne ka excuse nahi.** Slice bada lage toh scope feature tak limited rakho, lekin Python mein naya wrong-language code mat likho — validator fail karega.

## Auto Fast-Gate Rule (har edit par, bina poochhe)

- Har code/config edit ke turant baad sirf judi validation chalao: `make fast` (Windows par na ho to `python tools/benchmark.py impact --run`). Ordinary localized tasks mein yehi final task verification hai (strategy/risk/execution/broker/core changes par safety regression automatically escalate hoti hai).
- Full `make check` sirf mandatory triggers par chalao: Level 4 root config/build changes (`full gate required: True`), cross-layer/public-API changes, release (`tools/release.py`), EC2 deploy, ya `main` branch merge (`verify_gate`). Har localized task par `make check` mat chalao.
- Jo test flaky ho (timing/socket wala, jaise `test_auth_timeout_closes_quiet_client`) use gate ka blocker mat maano; alag se report karo.
- Shared/tracked files par gate tests live tree ko badal sakte hain; gate ke beech koi commit/edit mat karo, warna result hil jata hai.
- Behavioral/architectural milestones par hi `docs/ai_memory.md` update karo, aur ek line mein gate timing batao.

## Commit Style

Conventional commits, ek commit = ek kaam: `feat:` / `fix:` / `docs:` / `refactor:` / `test:` / `chore:`
```
feat: add candle zoom for the chart widget
fix: correct bar timestamp ordering in the repository
```
Public API badla → README update karo, tests saath mein, `make check` pass kiye bina commit nahi.

## GitHub Push — Hard Rule (NON-NEGOTIABLE)

**Bina user ke explicit command ke GitHub par KUCH bhi push/release/tag/PR nahi.**

- **LOCAL ≠ REMOTE, COMMIT ≠ PUSH, VERSION ≠ TAG, TAG ≠ RELEASE** — ek operation dusre se permission nahi deta
- Explicit permission hi push kara sakti hai: "GitHub par push karo", "main par push karo", "changes push karo", "commit aur push karo", "version release karo" (release workflow explicitly manga ho)
- Tests pass / task complete / commit bana / version update — **ye koi bhi push permission NAHI hai**
- Ambiguous commands ("kar do", "update kar do", "save kar do", "complete kar do") → **sirf local rakho**; agar remote intent possible ho to pucho: "GitHub par push karna hai ya sirf local changes rakhne hain?"
- Local work allowed: edit, tests, builds, validation, git status/diff, local commits (jab task appropriate ho)
- Push karte waqt: branch check → git status → git diff review → sirf requested changes push → **force-push kabhi nahi** (jab tak user explicitly na maange), branch switch/merge push ke liye nahi

## Main Branch Merge — Squash Merge Hard Rule (NON-NEGOTIABLE)

**`main` branch par development branch ke multiple intermediate commits direct push/merge karna SAKHT MANA HAI. `main` hamesha 100% CLEAN aur GREEN (✓) hona chahiye.**

1. **Development Isolation:** Saare intermediate commits, experiment, test fixes hamesha feature/development branch (`no1` ya dedicated branch) par honge.
2. **Squash Merge Mandatory:** Jab feature branch par saare tests green ho jayein aur user `main` me merge karne ko kahe, tab `main` me **HAMESHA Squash Merge** (`git merge --squash <branch>`) hoga:
   ```bash
   git checkout main
   git merge --squash <branch>
   git commit -m "<type>(<scope>): <summary>"
   git push origin main
   ```
3. **Zero Noise Guarantee:** Isse development ke dauran ke kisi bhi intermediate fail (`✗`) commit ka noise `main` par kabhi nahi aayega. `main` branch ki history hamesha clean, consolidated, aur **100% Green (✓)** rahegi.
4. **Direct Fast-Forward to Main Forbidden:** `main` par multi-commit direct fast-forward merge strictly prohibited hai.

## Forbidden

- `from x import *`, relative cross-module, dusre module ka internal import
- Widget ke andar EventBus/SQL, loader ke andar drawing, UI ke andar business logic
- Placeholder / mock / sample trading logic, TODO/FIXME, dead code
- Big-bang migration, naya language/framework bina approval
- **Bina explicit user command ke GitHub push/release/tag/PR** (upar wala Hard Rule)
- **`main` branch par multi-commit direct fast-forward merge** (HAMESHA `git merge --squash` use karo taaki `main` branch 100% Green rahe)

## Commands

| Command | Kaam |
|---|---|
| `make setup` | Sab kuch install karo |
| `make dev` | Charting app kholo (`python -m app`) |
| `make fast` | **Fast Inner Loop:** Sirf changed files test & lint karo (<2s, 100x speedup) |
| `make check-fast` | Fast lint, cargo check & governance without full gate |
| `make check` | Poora verification gate (sirf Level 4/public-API/release/deploy/main merge par) |
| `make format` | Formatting auto-fix |

> Windows note: Repository tooling uses GNU Make. Agar GNU Make installed nahi hai (`winget install ezwinports.make` ya `choco install make`), toh direct command run karo (`python tools/benchmark.py impact --run` for `fast`, etc.).

## Ek Line Mein

> Pehle Brain padho, code event-driven rakho, kaam ke baad Brain update karo — bas ye 3 baatein.
