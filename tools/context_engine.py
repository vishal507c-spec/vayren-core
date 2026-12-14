"""Context & execution engine (Phase 7).

Task -> route (Phase 5, reused) -> minimal context packet -> execution plan ->
targeted validation. Deterministic, compact, machine-readable. No repository
rediscovery per task; unknown tasks use controlled discovery (never guessed).

Levels: L0 task+route, L1 +primary files/symbols (default), L2 +deps/contracts/
callers/tests, L3 +change-surface/plan/forbidden/full validation.
Scopes (validation escalation): internal < contract < ownership < full.

Usage:
    python tools/context_engine.py --task "add strategy parameter"
    python tools/context_engine.py --task "x" --level L2 --scope contract --json
    python tools/context_engine.py --task "x" --modify src/strategy/sma.py
    python tools/context_engine.py --check
    python tools/context_engine.py --scope-check --planned a.py,b.py
"""

from __future__ import annotations

import argparse
import fnmatch
import functools
import hashlib
import json
import re
import subprocess
import sys
import time
from pathlib import Path

TOOLS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(TOOLS_DIR))

from route import load_routes, match_route, unknown_package  # noqa: E402

ROOT = TOOLS_DIR.parent
ROUTES_FILE = ROOT / "docs" / "task_routes.json"
POLICY_FILE = ROOT / "docs" / "ownership_policy.json"
CACHE_DIR = ROOT / ".context_cache"

LEVELS = ("L0", "L1", "L2", "L3")
SCOPES = ("internal", "contract", "ownership", "full")

CHAPTERS = (
    "src",
    "crates",
)

SYMBOL_DEF = re.compile(
    r"^\s*(?:pub\s+)?(?:async\s+)?(?:def|class|fn|struct|enum)\s+([A-Za-z_][A-Za-z0-9_]*)|^\s*(?:pub\s+)?(?:const|static)\s+([A-Za-z_][A-Za-z0-9_]*)|^\s*([A-Za-z_][A-Za-z0-9_]*)\s*="
)

# Scope -> validation level (deterministic escalation, existing commands only).
VALIDATION_LEVELS = {
    "internal": ["ruff check <files>", "ruff format --check <files>", "<targeted-tests>"],
    "contract": [
        "<targeted-tests>",
        "validate_imports",
        "validate_authority",
        "validate_routes",
        "language_ownership",
    ],
    "ownership": [
        "architecture_gate",
        "validate_authority",
        "validate_routes",
        "language_ownership",
        "validate_imports",
    ],
    "full": ["make check", "cargo test -p vayren-core --lib", "full pytest"],
}


def resolve_symbol(name: str, source: str) -> int | None:
    """Pure: 1-based definition line of a symbol in source text, else None."""
    for lineno, line in enumerate(source.splitlines(), 1):
        match = SYMBOL_DEF.match(line)
        if match:
            sym = match.group(1) or match.group(2) or match.group(3)
            if sym == name:
                return lineno
    return None


@functools.lru_cache(maxsize=8)
def _git_available(root: Path) -> bool:
    """Is `root` a git work tree? (never raises; drives the degraded path)"""
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--is-inside-work-tree"],
            cwd=root,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return False
    return proc.returncode == 0 and proc.stdout.strip() == "true"


_FALLBACK_CALLERS: dict[tuple[str, str, str], list[str]] = {}
_GIT_CALLERS: dict[tuple[str, str, str], list[str]] = {}
_IMMUTABLE_SOURCE_MAP: dict[tuple[str, str], str | None] | None = None


def _prefetch_callers(routes: list[dict], root: Path) -> None:
    """Populate _GIT_CALLERS across route symbols using one batched git grep."""
    if not _git_available(root):
        return
    pairs: list[tuple[str, str]] = []
    seen_pairs: set[tuple[str, str]] = set()
    root_key = str(root)
    for route in routes:
        for mod_path, names in route.get("symbols", {}).items():
            for name in names:
                pair = (name, mod_path)
                if (
                    pair not in seen_pairs
                    and (name, mod_path, root_key) not in _GIT_CALLERS
                    and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name)
                    and len(name) >= 2
                ):
                    seen_pairs.add(pair)
                    pairs.append(pair)
    if len(pairs) <= 1:
        return
    unique_names = sorted({name for name, _ in pairs})
    chunk_size = 64
    by_file: dict[str, list[str]] = {}
    for start in range(0, len(unique_names), chunk_size):
        chunk = unique_names[start : start + chunk_size]
        cmd = ["git", "grep", "-z", "-E"]
        for name in chunk:
            cmd.extend(["-e", name])
        cmd.extend(["--", *CHAPTERS])
        try:
            proc = subprocess.run(
                cmd,
                cwd=root,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="ignore",
                check=False,
            )
        except OSError:
            return
        if proc.returncode == 1:
            continue
        if proc.returncode != 0:
            return
        for raw_line in proc.stdout.splitlines():
            rel, sep, text = raw_line.partition("\x00")
            rel = rel.strip()
            if not sep or not rel or "/tests/" in rel:
                continue
            by_file.setdefault(rel, []).append(text)
    joined = {rel: "\n".join(lines) for rel, lines in by_file.items()}
    compiled = {name: re.compile(name, re.MULTILINE) for name in unique_names}
    for name, mod_path in pairs:
        pat = compiled[name]
        hits = sorted(rel for rel, txt in joined.items() if rel != mod_path and pat.search(txt))[
            :10
        ]
        _GIT_CALLERS[(name, mod_path, root_key)] = hits


def _scan_callers(name: str, defining_file: str, root: Path, limit: int = 10) -> list[str]:
    """Full-tree text scan for callers — the no-git fallback for `git grep -l`.

    Same product-chapter scope and same exclusions as the git path, so the
    caller list is not silently EMPTY (an empty list reads as "nobody calls
    this", which under-scopes every downstream decision).
    """
    key = (name, defining_file, str(root))
    cached = _FALLBACK_CALLERS.get(key)
    if cached is not None:
        return cached
    needle = re.compile(rf"\b{re.escape(name)}\b")
    hits: list[str] = []
    for chapter in CHAPTERS:
        base = root / chapter
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*")):
            if not path.is_file() or path.suffix not in (".py", ".rs", ".slint"):
                continue
            rel = path.relative_to(root).as_posix()
            if rel == defining_file or "/tests/" in rel:
                continue
            try:
                text = path.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            if needle.search(text):
                hits.append(rel)
    result = sorted(hits)[:limit]
    _FALLBACK_CALLERS[key] = result
    return result


def find_callers(name: str, defining_file: str, root: Path = ROOT) -> list[str]:
    """Targeted single-grep caller lookup (product chapters only, def file excluded).

    Degrades to a full-tree scan when git is unavailable: a warning plus a real
    answer, never a silent `[]`.
    """
    key = (name, defining_file, str(root))
    cached = _GIT_CALLERS.get(key)
    if cached is not None:
        return cached
    if not _git_available(root):
        print(
            f"warn: no git work tree at {root}; caller scan for '{name}' falls back "
            "to a full-tree text scan",
            file=sys.stderr,
        )
        res = _scan_callers(name, defining_file, root)
        _GIT_CALLERS[key] = res
        return res
    try:
        proc = subprocess.run(
            ["git", "grep", "-l", "-E", "-e", name, "--", *CHAPTERS],
            cwd=root,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as exc:
        print(
            f"warn: git grep failed for '{name}' ({exc}); using a full-tree scan",
            file=sys.stderr,
        )
        res = _scan_callers(name, defining_file, root)
        _GIT_CALLERS[key] = res
        return res
    if proc.returncode != 0:
        # rc 1 = no match (a real answer); anything else is a broken probe.
        if proc.returncode != 1:
            print(
                f"warn: git grep exited {proc.returncode} for '{name}'; using a full-tree scan",
                file=sys.stderr,
            )
            res = _scan_callers(name, defining_file, root)
            _GIT_CALLERS[key] = res
            return res
        _GIT_CALLERS[key] = []
        return []
    res = sorted(
        line.strip()
        for line in proc.stdout.splitlines()
        if line.strip() and line.strip() != defining_file and "/tests/" not in line
    )[:10]
    _GIT_CALLERS[key] = res
    return res


_ORIG_FIND_CALLERS = find_callers


def symbol_snippet(source: str, line: int | None, window: int) -> str:
    """Pure: window lines around a 1-based definition line (bounded excerpt)."""
    if not line or window <= 0:
        return ""
    window = min(window, 40)
    lines = source.splitlines()
    start = max(0, line - 1 - window)
    return "\n".join(f"{n + 1}: {lines[n]}" for n in range(start, min(len(lines), line + window)))


def _read_source_cached(mod_path: str, root: Path) -> str | None:
    if _IMMUTABLE_SOURCE_MAP is not None:
        key = (str(root), mod_path)
        if key in _IMMUTABLE_SOURCE_MAP:
            return _IMMUTABLE_SOURCE_MAP[key]
    try:
        text = (root / mod_path).read_text(encoding="utf-8")
    except OSError:
        text = None
    if _IMMUTABLE_SOURCE_MAP is not None:
        _IMMUTABLE_SOURCE_MAP[(str(root), mod_path)] = text
    return text


def symbol_context(route: dict, root: Path = ROOT, window: int = 0) -> dict[str, dict]:
    """Resolve every route symbol: file, line, callers, contract surface."""
    resolved: dict[str, dict] = {}
    for mod_path, names in route.get("symbols", {}).items():
        source = _read_source_cached(mod_path, root)
        if source is None:
            resolved.update({n: {"file": mod_path, "line": None} for n in names})
            continue
        for name in names:
            line = resolve_symbol(name, source)
            entry: dict = {
                "file": mod_path,
                "line": line,
                "callers": find_callers(name, mod_path, root) if line else [],
            }
            snippet = symbol_snippet(source, line, window)
            if snippet:
                entry["snippet"] = snippet
            resolved[name] = entry
    return resolved


def change_surface(route: dict) -> dict:
    """Change-surface block straight from route metadata (no inference)."""
    cs = route.get("change_surface", {})
    tests = route.get("tests", {})
    return {
        "likely_changed": cs.get("likely_changed", []),
        "affected_interfaces": cs.get("affected_interfaces", []),
        "affected_modules": cs.get("affected_modules", []),
        "required_tests": cs.get("required_tests", tests.get("command", tests.get("note", ""))),
    }


def select_tests(route: dict, scope: str) -> dict:
    """Targeted tests first; escalate only by scope. Reports its reason."""
    tests = route.get("tests", {})
    targeted = tests.get("command", tests.get("note", "validators only"))
    if scope == "internal":
        return {
            "targeted": targeted,
            "escalated": None,
            "reason": "isolated scope: module tests only",
        }
    if scope == "contract":
        return {
            "targeted": targeted,
            "escalated": "validators (imports/authority/routes/language)",
            "reason": "interface scope: contract validators added",
        }
    if scope == "ownership":
        return {
            "targeted": targeted,
            "escalated": "full architecture gate + authority + routes + language",
            "reason": "ownership scope: complete gate required",
        }
    return {
        "targeted": "full pytest + cargo test -p vayren-core --lib",
        "escalated": "make check",
        "reason": "full scope: global validation required",
    }


def escalate(scope: str, drift: bool) -> tuple[str, list[str]]:
    """Validation level for a scope; scope drift escalates exactly one level."""
    order = ["internal", "contract", "ownership", "full"]
    level = scope if scope in order else "internal"
    if drift:
        level = order[min(order.index(level) + 1, 3)]
    commands = list(VALIDATION_LEVELS[level])
    return level, commands


def safety_check(route: dict, targets: list[str], root: Path = ROOT) -> list[dict]:
    """Pre-modification verification per target. Empty list = safe to plan."""
    blocked: list[dict] = []
    language = str(route.get("language", ""))
    allowed_exts = {
        "PYTHON": {".py"},
        "RUST": {".rs"},
        "SLINT": {".slint"},
        "PYTHON+RUST": {".py", ".rs"},
        "RUST+SLINT": {".rs", ".slint"},
    }
    for target in targets:
        if not (root / target).is_file():
            blocked.append(
                {
                    "target": target,
                    "reason": "target file does not exist",
                    "fix": f"route to an existing file (see {route.get('key')} primary_files)",
                }
            )
            continue
        if any(fnmatch.fnmatch(target, pat) for pat in route.get("forbidden", [])):
            blocked.append(
                {
                    "target": target,
                    "reason": "target is in route forbidden areas",
                    "fix": "pick a target inside the route change surface",
                }
            )
            continue
        if Path(target).suffix not in allowed_exts.get(language, set()):
            blocked.append(
                {
                    "target": target,
                    "reason": f"target language drifts from route {language}",
                    "fix": "match the route language or file a policy change",
                }
            )
    return blocked


def scope_check(planned: list[str], actual: list[str], forbidden: list[str]) -> dict:
    """Planned vs actual changed files. Block on forbidden, escalate on drift."""
    planned_set, actual_set = set(planned), set(actual)
    unexpected = sorted(actual_set - planned_set)
    forbidden_hit = sorted(u for u in unexpected if any(fnmatch.fnmatch(u, p) for p in forbidden))
    if forbidden_hit:
        return {
            "planned": sorted(planned_set),
            "actual": sorted(actual_set),
            "unexpected": unexpected,
            "action": "block",
        }
    if unexpected:
        return {
            "planned": sorted(planned_set),
            "actual": sorted(actual_set),
            "unexpected": unexpected,
            "action": "escalate",
        }
    return {
        "planned": sorted(planned_set),
        "actual": sorted(actual_set),
        "unexpected": [],
        "action": "ok",
    }


def _cache_key(task: str, level: str, scope: str, window: int = 0) -> str:
    digest = hashlib.sha1()
    digest.update(" ".join(task.lower().split()).encode())
    digest.update(f"{level}/{scope}/{window}".encode())
    for path in (ROUTES_FILE, POLICY_FILE):
        try:
            digest.update(path.read_bytes())
        except OSError:
            digest.update(b"missing")
    return digest.hexdigest()[:16]


def build_packet(
    task: str,
    routes: list[dict],
    level: str = "L1",
    scope: str = "internal",
    use_cache: bool = True,
    window: int = 0,
) -> tuple[dict, str]:
    """Deterministic packet builder. Returns (packet, cache_status)."""
    started = time.perf_counter()
    if level not in LEVELS:
        return (
            {
                "status": "CONTEXT FAIL",
                "rule": "bad-level",
                "task": task,
                "reason": f"unknown level {level}",
                "fix": f"use one of {LEVELS}",
            },
            "miss",
        )
    if scope not in SCOPES:
        return (
            {
                "status": "CONTEXT FAIL",
                "rule": "bad-scope",
                "task": task,
                "reason": f"unknown scope {scope}",
                "fix": f"use one of {SCOPES}",
            },
            "miss",
        )
    cache_file: Path | None = None
    if use_cache:
        cache_file = CACHE_DIR / f"{_cache_key(task, level, scope, window)}.json"
        if cache_file.is_file():
            try:
                return json.loads(cache_file.read_text(encoding="utf-8")), "hit"
            except (OSError, ValueError):
                pass
    route, how = match_route(task, routes)
    if route is None:
        packet = {"status": "UNKNOWN", **unknown_package(task)}
        _store_cache(cache_file, packet, use_cache)
        return packet, "miss"
    packet = {
        "status": "OK",
        "task": " ".join(task.split()),
        "matched_by": how,
        "route": route.get("key"),
        "owner": route.get("owner_module"),
        "language": route.get("language"),
        "domain": route.get("domain"),
    }
    if level in ("L1", "L2", "L3"):
        packet["primary_files"] = route.get("primary_files", [])
        packet["symbols"] = symbol_context(route, window=window)
    if level in ("L2", "L3"):
        packet["secondary_files"] = route.get("secondary_files", [])
        packet["depends_on"] = route.get("depends_on", [])
        packet["depended_on_by"] = route.get("depended_on_by", [])
        packet["contract"] = route.get("contract", "")
        packet["tests"] = select_tests(route, scope)
    if level == "L3":
        packet["change_surface"] = change_surface(route)
        packet["forbidden"] = route.get("forbidden", [])
        _, commands = escalate(scope, drift=False)
        packet["validation"] = commands
    else:
        packet["forbidden"] = route.get("forbidden", [])
    packet["meta"] = {
        "level": level,
        "scope": scope,
        "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
    }
    _store_cache(cache_file, packet, use_cache)
    return packet, "miss"


def _store_cache(cache_file: Path | None, packet: dict, use_cache: bool) -> None:
    if not use_cache or cache_file is None:
        return
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        cache_file.write_text(json.dumps(packet, indent=2), encoding="utf-8")
    except OSError:
        pass


def execution_plan(packet: dict, modify: list[str]) -> dict:
    """READ/MODIFY/TEST/VALIDATE/FORBIDDEN plan from packet + safety check."""
    if packet.get("status") != "OK":
        return packet
    return {
        "READ": [
            f"{s['file']}:{s['line']}" for s in packet.get("symbols", {}).values() if s.get("line")
        ]
        + packet.get("primary_files", [])[:3],
        "MODIFY": modify,
        "TEST": packet.get("tests", {}).get("targeted", packet.get("tests", "")),
        "VALIDATE": packet.get("validation", ["<targeted-tests>"]),
        "FORBIDDEN": packet.get("forbidden", []),
    }


def _brief_tail(path: Path, max_lines: int = 24) -> list[str]:
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    start = max(0, len(lines) - max_lines)
    return [f"{n + 1}: {lines[n]}" for n in range(start, len(lines))]


def _ownership_verdict(paths: list[str], root: Path = ROOT) -> str:
    """Resolve compact language/retention status directly from policy + retention JSON."""
    try:
        policy = json.loads((root / "docs" / "ownership_policy.json").read_text(encoding="utf-8"))
        retention = json.loads(
            (root / "docs" / "language_retention.json").read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        return "UNKNOWN (policy unreadable)"
    rules = [r for r in policy.get("rules", []) if isinstance(r, dict)]
    rfiles = retention.get("files", {}) if isinstance(retention, dict) else {}
    verdicts: list[str] = []
    for rel in paths[:3]:
        lang = "UNMAPPED"
        for rule in rules:
            prefixes = rule.get("directory_prefixes", [])
            excl = rule.get("excluded_subpaths", [])
            if any(rel == p.rstrip("/") or rel.startswith(p) for p in prefixes) and not any(
                rel == s.rstrip("/") or rel.startswith(s) for s in excl
            ):
                lang = str(rule.get("required_language") or rule.get("language", "?"))
                break
        state = (
            rfiles.get(rel, {}).get("state", "NONE")
            if isinstance(rfiles.get(rel), dict)
            else "NONE"
        )
        verdicts.append(f"{rel}={lang}(retention:{state})")
    return ", ".join(verdicts) or "OK"


def _resolve_test_targets(route: dict, primary_files: list[str], root: Path = ROOT) -> list[str]:
    """Return concrete test file paths for a route cleanly without discovery."""
    found: list[str] = []
    tests_meta = route.get("tests", {})
    cmd = str(tests_meta.get("command", ""))
    for token in cmd.split():
        norm = token.replace("\\", "/").strip(",;")
        if "test_" in norm and norm.endswith(".py") and (root / norm).is_file():
            if norm not in found:
                found.append(norm)
        elif norm.endswith("/tests") and (root / norm).is_dir():
            for p in sorted((root / norm).glob("test_*.py"))[:3]:
                rel = p.relative_to(root).as_posix()
                if rel not in found:
                    found.append(rel)
    if not found and primary_files:
        parts = primary_files[0].split("/")
        if len(parts) >= 2:
            tdir = root / parts[0] / parts[1] / "tests"
            if tdir.is_dir():
                exact = tdir / f"test_{Path(primary_files[0]).stem}.py"
                if exact.is_file():
                    found.append(exact.relative_to(root).as_posix())
                for p in sorted(tdir.glob("test_*.py")):
                    rel = p.relative_to(root).as_posix()
                    if rel not in found:
                        found.append(rel)
                    if len(found) >= 3:
                        break
    return found[:4]


def _fallback_brief_route(task: str, routes: list[dict]) -> dict | None:
    """Resolve normalized key/path or multi-token alias overlap for --brief only."""
    norm_tokens = re.findall(r"[a-z0-9]+", task.lower())
    if not norm_tokens:
        return None
    norm_key = "-".join(norm_tokens)
    norm_space = " ".join(norm_tokens)
    for route in routes:
        if str(route.get("key", "")).lower() == norm_key:
            return route
        if any(
            " ".join(re.findall(r"[a-z0-9]+", str(a).lower())) == norm_space
            for a in route.get("aliases", [])
        ):
            return route
    low_task = task.lower().replace("\\", "/")
    for route in routes:
        for rel in route.get("primary_files", []):
            if str(rel).lower() in low_task:
                return route
    stop = {
        "add",
        "fix",
        "update",
        "the",
        "a",
        "an",
        "in",
        "for",
        "to",
        "of",
        "on",
        "with",
        "helper",
        "test",
        "tests",
    }
    task_set = {t for t in norm_tokens if len(t) >= 3 and t not in stop}
    if len(task_set) < 2:
        return None
    best: dict | None = None
    best_score = (0, 0)
    for idx, route in enumerate(routes):
        bag_text = " ".join(
            [
                str(route.get("key", "")),
                str(route.get("domain", "")),
                str(route.get("owner_module", "")),
            ]
            + [str(a) for a in route.get("aliases", [])]
        )
        route_set = set(re.findall(r"[a-z0-9]+", bag_text.lower()))
        overlap = len(task_set & route_set)
        if overlap >= 2 and (overlap, -idx) > best_score:
            best = route
            best_score = (overlap, -idx)
    return best


_EXPLICIT_PATH_RE = re.compile(r"(?:src|crates|tools|docs)/[A-Za-z0-9_./-]+\.[A-Za-z0-9]+")


def _render_direct_path_brief(task: str, paths: list[str], root: Path = ROOT) -> str | None:
    """Synthesize a single-command brief directly when explicit existing paths are named."""
    valid = [p for p in dict.fromkeys(p.replace("\\", "/") for p in paths) if (root / p).is_file()]
    if not valid:
        return None
    primary = [p for p in valid if "/tests/" not in p] or valid
    explicit_tests = [p for p in valid if "/tests/" in p]
    resolved_tests = explicit_tests + [
        t for t in _resolve_test_targets({}, primary, root=root) if t not in explicit_tests
    ]
    lines = [
        f"TASK: {task}",
        f"ROUTE: direct-file ({primary[0]})",
        f"OWNERSHIP: {_ownership_verdict(primary, root=root)}",
        f"PRIMARY_FILES: {', '.join(primary)}",
        f"TEST_FILES: {', '.join(resolved_tests[:4]) if resolved_tests else 'see VALIDATE'}",
        "VALIDATE: python tools/benchmark.py impact --run",
    ]
    tail = _brief_tail(root / primary[0], max_lines=22)
    if tail:
        lines.append(f"--- TAIL {primary[0]} ---")
        lines.extend(tail)
    if resolved_tests:
        tpath = root / resolved_tests[0]
        try:
            tlines = tpath.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            tlines = []
        if tlines:
            lines.append(f"--- TEST HEAD+TAIL {resolved_tests[0]} ---")
            lines.extend(f"{n + 1}: {tlines[n]}" for n in range(min(18, len(tlines))))
            if len(tlines) > 18:
                lines.append("...")
                start = max(18, len(tlines) - 18)
                lines.extend(f"{n + 1}: {tlines[n]}" for n in range(start, len(tlines)))
    return "\n".join(lines)


def render_brief(packet: dict, routes: list[dict] | None = None, root: Path = ROOT) -> str:
    """Single-command brief (~0.3s): route, ownership, file tail slices, test slices, verify cmd."""
    all_routes = load_routes() if routes is None else routes
    if packet.get("status") == "UNKNOWN":
        task_text = str(packet.get("task", ""))
        fallback = _fallback_brief_route(task_text, all_routes)
        if fallback is not None:
            packet, _ = build_packet(
                str(fallback.get("key", "")), all_routes, level="L1", use_cache=False
            )
        else:
            explicit = _EXPLICIT_PATH_RE.findall(task_text.replace("\\", "/"))
            direct = _render_direct_path_brief(task_text, explicit, root=root)
            if direct is not None:
                return direct
    if packet.get("status") != "OK":
        return render_handoff(packet)
    route_obj = None
    for r in all_routes:
        if r.get("key") == packet.get("route"):
            route_obj = r
            break
    primary = list(packet.get("primary_files", []))
    test_files = _resolve_test_targets(route_obj or {}, primary, root=root)
    lines = [
        f"TASK: {packet.get('task')}",
        f"ROUTE: {packet.get('route')} ({packet.get('owner')}, {packet.get('language')})",
        f"OWNERSHIP: {_ownership_verdict(primary, root=root)}",
        f"PRIMARY_FILES: {', '.join(primary)}",
        f"TEST_FILES: {', '.join(test_files) if test_files else 'see VALIDATE'}",
        "VALIDATE: python tools/benchmark.py impact --run",
    ]
    for name, info in list(packet.get("symbols", {}).items())[:6]:
        if info.get("line"):
            lines.append(f"SYMBOL: {info['file']}:{info['line']} ({name})")
    if primary:
        tail = _brief_tail(root / primary[0], max_lines=22)
        if tail:
            lines.append(f"--- TAIL {primary[0]} ---")
            lines.extend(tail)
    if test_files:
        tpath = root / test_files[0]
        try:
            tlines = tpath.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            tlines = []
        if tlines:
            lines.append(f"--- TEST HEAD+TAIL {test_files[0]} ---")
            lines.extend(f"{n + 1}: {tlines[n]}" for n in range(min(18, len(tlines))))
            if len(tlines) > 18:
                lines.append("...")
                start = max(18, len(tlines) - 18)
                lines.extend(f"{n + 1}: {tlines[n]}" for n in range(start, len(tlines)))
    return "\n".join(lines)


def render_handoff(packet: dict) -> str:
    """Compact §13 handoff text."""
    if packet.get("status") == "UNKNOWN":
        lines = [f"TASK\n{packet.get('task')} -> UNKNOWN", "", "ROUTE", "controlled discovery:"]
        lines.extend(f"- {step}" for step in packet.get("next", []))
        return "\n".join(lines)
    if packet.get("status") != "OK":
        return (
            "CONTEXT FAIL\n\n"
            f"rule: {packet.get('rule')}\n"
            f"task: {packet.get('task')}\n"
            f"reason: {packet.get('reason')}\n"
            f"fix: {packet.get('fix')}"
        )
    lines = [
        "TASK",
        str(packet.get("task")),
        "",
        f"ROUTE\n{packet.get('route')} ({packet.get('matched_by')})",
        "",
        f"OWNER\n{packet.get('owner')}",
        "",
        f"LANGUAGE\n{packet.get('language')}",
        "",
        "READ",
    ]
    for path in packet.get("primary_files", []):
        lines.append(f"- {path}")
    for name, info in packet.get("symbols", {}).items():
        if info.get("line"):
            lines.append(f"- {info['file']}:{info['line']} ({name})")
    if "change_surface" in packet:
        lines += [
            "",
            "CHANGE",
            f"- likely: {', '.join(packet['change_surface'].get('likely_changed', []))}",
        ]
    if "tests" in packet:
        tests = packet["tests"]
        lines += ["", "TEST", f"- {tests.get('targeted') if isinstance(tests, dict) else tests}"]
    if "validation" in packet:
        lines += ["", "VALIDATE"] + [f"- {c}" for c in packet["validation"]]
    lines += ["", "FORBIDDEN"] + [f"- {f}" for f in packet.get("forbidden", [])]
    return "\n".join(lines)


def self_check(routes: list[dict] | None = None) -> list[str]:
    """Engine + metadata self-validation (CI): schema, resolvability, determinism."""
    global _IMMUTABLE_SOURCE_MAP
    routes = load_routes() if routes is None else routes
    errors: list[str] = []
    required = {"key", "owner_module", "language", "primary_files", "validation", "forbidden"}
    prev_sources = _IMMUTABLE_SOURCE_MAP
    _IMMUTABLE_SOURCE_MAP = {}
    try:
        if find_callers is _ORIG_FIND_CALLERS:
            _prefetch_callers(routes, ROOT)
        for route in routes:
            key = str(route.get("key", "?"))
            missing = required - set(route.keys())
            if missing:
                errors.append(f"{key}: packet schema missing {sorted(missing)}")
            packet, _ = build_packet(key, routes, level="L3", use_cache=False)
            if packet.get("status") != "OK":
                errors.append(f"{key}: self-route failed")
                continue
            for name, info in packet.get("symbols", {}).items():
                if info.get("line") is None:
                    errors.append(f"{key}: symbol '{name}' has no line")
            again, _ = build_packet(key, routes, level="L3", use_cache=False)
            content = {k: v for k, v in packet.items() if k != "meta"}
            content_again = {k: v for k, v in again.items() if k != "meta"}
            if content_again != content:
                errors.append(f"{key}: nondeterministic packet")
    finally:
        _IMMUTABLE_SOURCE_MAP = prev_sources
    if not routes:
        errors.append("no routes loaded")
    return errors


def _actual_changed(root: Path = ROOT) -> list[str]:
    try:
        diff = subprocess.run(
            ["git", "diff", "--name-only", "HEAD"],
            cwd=root,
            capture_output=True,
            text=True,
            check=False,
        ).stdout.splitlines()
        others = subprocess.run(
            ["git", "ls-files", "--others", "--exclude-standard"],
            cwd=root,
            capture_output=True,
            text=True,
            check=False,
        ).stdout.splitlines()
    except OSError:
        return []
    return sorted({line.strip() for line in diff + others if line.strip()})


def validate_packet(packet: dict, root: Path = ROOT) -> list[str]:
    """Verify a generated packet is still valid (stale content fails loudly)."""
    problems: list[str] = []
    if packet.get("status") != "OK":
        return ["packet status is not OK"]
    routes = load_routes()
    route, _ = match_route(str(packet.get("task", "")), routes)
    if route is None or route.get("key") != packet.get("route"):
        problems.append("route no longer resolves to the packet route")
        return problems
    for path in packet.get("primary_files", []):
        if not (root / path).is_file():
            problems.append(f"primary file gone: {path}")
    for name, info in packet.get("symbols", {}).items():
        if info.get("line") is None:
            problems.append(f"symbol unresolved: {name}")
    try:
        tracked = subprocess.run(
            ["git", "ls-files"], cwd=root, capture_output=True, text=True, check=False
        ).stdout.splitlines()
        existing = {line.strip() for line in tracked if line.strip()}
    except OSError:
        existing = set()
    for pattern in packet.get("forbidden", []):
        if existing and not fnmatch.filter(existing, pattern):
            problems.append(f"forbidden pattern matches nothing: {pattern}")
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build a minimal task context packet")
    parser.add_argument("--task", default="")
    parser.add_argument("--level", default="L1", choices=list(LEVELS))
    parser.add_argument("--scope", default="internal", choices=list(SCOPES))
    parser.add_argument("--modify", default="", help="comma-separated planned files")
    parser.add_argument("--json", action="store_true")
    parser.add_argument(
        "--brief",
        action="store_true",
        help="compact one-shot AI brief (route + ownership + target/test slices + verify cmd)",
    )
    parser.add_argument("--plan", action="store_true")
    parser.add_argument("--explain", action="store_true")
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--scope-check", action="store_true")
    parser.add_argument(
        "--planned", default="", help="comma-separated planned files for scope check"
    )
    parser.add_argument("--no-cache", action="store_true")
    parser.add_argument(
        "--context-lines",
        type=int,
        default=0,
        help="definition-window lines per symbol (0 = file:line only, max 40)",
    )
    parser.add_argument(
        "--validate",
        action="store_true",
        help="verify the generated packet is still valid (route fresh, files/symbols resolve)",
    )
    args = parser.parse_args(argv)
    routes = load_routes()

    if args.check:
        errors = self_check(routes)
        if errors:
            print("CONTEXT FAIL")
            for error in errors[:20]:
                print(f"  - {error}")
            return 1
        print(f"Context self-check PASSED ({len(routes)} routes)")
        return 0

    if args.scope_check:
        planned = [p.strip() for p in args.planned.split(",") if p.strip()]
        route, _ = match_route(args.task, routes)
        forbidden = route.get("forbidden", []) if route else []
        result = scope_check(planned, _actual_changed(), forbidden)
        if result["action"] == "block":
            print("SCOPE DRIFT")
            print(f"planned: {result['planned']}")
            print(f"actual: {result['actual']}")
            print(f"unexpected: {result['unexpected']}")
            print("action: block (forbidden area touched)")
            return 1
        if result["action"] == "escalate":
            print("SCOPE DRIFT")
            print(f"planned: {result['planned']}")
            print(f"actual: {result['actual']}")
            print(f"unexpected: {result['unexpected']}")
            print("action: escalate validation one level")
            return 0
        print("scope OK (no drift)")
        return 0

    packet, cache = build_packet(
        args.task, routes, args.level, args.scope, not args.no_cache, args.context_lines
    )
    packet["meta"] = {**packet.get("meta", {}), "cache": cache}
    if packet.get("status") == "UNKNOWN":
        if args.brief and not args.json:
            brief_text = render_brief(packet, routes)
            print(brief_text)
            return 2 if (brief_text.startswith("TASK\n") and "-> UNKNOWN" in brief_text) else 0
        print(render_handoff(packet) if not args.json else json.dumps(packet, indent=2))
        return 2
    if packet.get("status") != "OK":
        print(render_handoff(packet))
        return 1
    if args.validate:
        problems = validate_packet(packet)
        if problems:
            print("CONTEXT FAIL")
            for problem in problems:
                print(f"  - {problem}")
            return 1
        print(f"context valid ({packet.get('route')}, {args.level}/{args.scope})")
        return 0
    modify = [m.strip() for m in args.modify.split(",") if m.strip()]
    if modify:
        route, _ = match_route(args.task, routes)
        blocked = safety_check(route or {}, modify) if route else []
        if blocked:
            first = blocked[0]
            print("EXECUTION BLOCKED")
            print(f"reason: {first['reason']} ({first['target']})")
            print("canonical: route change surface")
            print(f"fix: {first['fix']}")
            return 1
        # Boundary auto-escalation (§7): modify targets spanning languages can
        # never stay at internal scope. Single-language modifies keep the
        # requested scope (the route's own validation already covers them).
        target_langs = {Path(m).suffix for m in modify}
        if args.scope == "internal" and len(target_langs) > 1:
            args.scope = "contract"
            packet, _ = build_packet(
                args.task, routes, args.level, args.scope, not args.no_cache, args.context_lines
            )
            print("note: boundary crossed -> validation escalated to contract")
    if args.explain:
        route, how = match_route(args.task, routes)
        print(f"task normalized: '{' '.join(args.task.split()).lower()}'")
        print(f"route: {route.get('key') if route else None} (matched by {how})")
        print(render_handoff(packet) if not args.json else json.dumps(packet, indent=2))
        return 0
    if args.plan:
        output = execution_plan(packet, modify)
        print(json.dumps(output, indent=2) if args.json else render_handoff(packet))
        return 0
    if args.brief and not args.json:
        print(render_brief(packet, routes))
        return 0
    print(json.dumps(packet, indent=2) if args.json else render_handoff(packet))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
