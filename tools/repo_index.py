"""Always-warm repository index (Phase 2).

Acceleration layer over the Phase-1 derived graph (`docs/repo_graph.json`).
Layers: canonical sources -> derived graph (authority) -> warm lookup index
(speed only) -> index state/metadata. If the warm index ever disagrees with
the graph or canonical sources, the graph/canonical sources win.

Change -> manifest diff -> incremental patch or full rebuild -> validate ->
atomic publish. Failures keep the previous valid index (fail closed: stale
data is never served as fresh).

Usage:
    python tools/repo_index.py --refresh [--full]
    python tools/repo_index.py --status
    python tools/repo_index.py --check
    python tools/repo_index.py --stats
    python tools/repo_index.py --query module --name src/strategy
"""

from __future__ import annotations

import argparse
import ast
import contextlib
import hashlib
import json
import os
import pickle
import shutil
import sqlite3
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

TOOLS_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = TOOLS_DIR
sys.path.insert(0, str(TOOLS_DIR))

import repo_graph  # noqa: E402
from validate_repo_graph import validate_graph  # noqa: E402

ROOT = TOOLS_DIR.parent
INDEX_DIR = ROOT / ".repo_index"
STATE_FILE = INDEX_DIR / "state.json"
MANIFEST_FILE = INDEX_DIR / "manifest.json"
FILEMETA_FILE = INDEX_DIR / "filemeta.json"
LOOKUP_FILE = INDEX_DIR / "lookup.pkl"
LOCK_DIR = INDEX_DIR / "lock"

INDEX_VERSION = 1
PICKLE_PROTOCOL = 4
LOCK_TIMEOUT_S = 10.0
LOCK_STALE_S = 120.0


def _canonical_relpaths() -> tuple[str, ...]:
    """Hashed canonical inputs, resolved from current path constants (sandboxable)."""
    return tuple(
        p.relative_to(repo_graph.ROOT).as_posix()
        for p in (
            repo_graph.POLICY_PATH,
            repo_graph.RETENTION_PATH,
            repo_graph.ROUTES_PATH,
            repo_graph.CONTRACTS_PATH,
            repo_graph.TOOLS_DIR / "validate_imports.py",
            repo_graph.TOOLS_DIR / "repo_graph.py",
        )
    )


class IndexError(Exception):
    """Refresh/validation failure — previous valid index is preserved."""


class IndexLockedError(Exception):
    """Another update holds the lock (fail closed, nothing was changed)."""


def _sha_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _normalized_bytes(data: bytes) -> bytes:
    return data.replace(b"\r\n", b"\n").replace(b"\r", b"\n")


def _normalized_file_sha(path: Path) -> str:
    return _sha_bytes(_normalized_bytes(path.read_bytes()))


def _sha_file(path: Path) -> str:
    return _sha_bytes(path.read_bytes())


def _rel_posix(path: Path) -> str:
    return path.relative_to(ROOT).as_posix()


_SCANDIR_EXCLUDED = repo_graph.EXCLUDED_DIRS | {".repo_index", ".context_cache", ".forensics"}
_SQLITE_MISS = object()
_JSON_MEMO: dict[Path, tuple[int, int, dict | list]] = {}
_LOOKUP_MEMO: dict[tuple[Path, Path], tuple[int, int, dict]] = {}


def _sqlite_path() -> Path:
    return LOOKUP_FILE.parent / "index.sqlite"


def _invalidate_memos() -> None:
    for path in (STATE_FILE, MANIFEST_FILE, FILEMETA_FILE):
        _JSON_MEMO.pop(path, None)
    _LOOKUP_MEMO.pop((LOOKUP_FILE, STATE_FILE), None)


def _canonical_stats() -> dict[str, list[int]]:
    out: dict[str, list[int]] = {}
    for rel in _canonical_relpaths():
        entry = _stat_entry(ROOT / rel)
        if entry is not None:
            out[rel] = [entry[0], entry[1]]
    return out


def _scan_module_stats(modules: list[str]) -> dict[str, tuple[int, int]]:
    """Single-pass os.scandir over module roots, pruning excluded dirs before descending."""
    stats: dict[str, tuple[int, int]] = {}
    extensions = repo_graph.INDEX_EXTENSIONS
    excluded = _SCANDIR_EXCLUDED
    for mid in modules:
        mod_dir = ROOT / mid
        if not mod_dir.is_dir():
            continue
        stack = [mod_dir]
        while stack:
            current = stack.pop()
            try:
                with os.scandir(current) as it:
                    for entry in it:
                        name = entry.name
                        if entry.is_dir(follow_symlinks=False):
                            if name not in excluded and not name.startswith(".venv"):
                                stack.append(Path(entry.path))
                            continue
                        if not entry.is_file(follow_symlinks=False):
                            continue
                        _, dot, ext = name.rpartition(".")
                        if not dot or f".{ext}" not in extensions:
                            continue
                        try:
                            st = entry.stat(follow_symlinks=False)
                        except OSError:
                            continue
                        rel = Path(entry.path).relative_to(ROOT).as_posix()
                        stats[rel] = (st.st_size, st.st_mtime_ns)
            except OSError:
                continue
    return stats


def _read_json(path: Path) -> dict | list | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, (dict, list)) else None


def _read_json_cached(path: Path) -> dict | list | None:
    try:
        st = path.stat()
    except OSError:
        _JSON_MEMO.pop(path, None)
        return None
    cached = _JSON_MEMO.get(path)
    if cached is not None and cached[0] == st.st_size and cached[1] == st.st_mtime_ns:
        return cached[2]
    data = _read_json(path)
    if data is not None:
        _JSON_MEMO[path] = (st.st_size, st.st_mtime_ns, data)
    return data


def _atomic_replace(src: Path, dst: Path, attempts: int = 80, delay: float = 0.025) -> None:
    """Replace `dst` with `src` atomically, tolerating Windows file locks.

    On Windows `os.replace` can fail with PermissionError when an antivirus,
    indexer, or another reader briefly holds the destination. The replacement
    is retried rather than failing the whole refresh; the previous valid index
    is only replaced once this succeeds.
    """
    last: BaseException | None = None
    for _ in range(attempts):
        try:
            os.replace(src, dst)
            return
        except (PermissionError, OSError) as exc:
            last = exc
            time.sleep(delay)
    if last is not None:
        raise last


def _write_json_atomic(path: Path, payload: dict | list, *, compact: bool = False) -> None:
    if compact:
        text = json.dumps(payload, separators=(",", ":"), sort_keys=True)
    else:
        text = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}")
    tmp.write_text(text, encoding="utf-8", newline="\n")
    _atomic_replace(tmp, path)
    _JSON_MEMO.pop(path, None)


def _manifest_paths(modules: list[str]) -> list[str]:
    """Every hashed input: indexed sources + canonical files (sorted)."""
    paths: set[str] = set(_canonical_relpaths())
    paths.update(_scan_module_stats(modules))
    return sorted(paths)


def _fast_changed_from_stats(
    manifest: dict[str, dict], module_stats: dict[str, tuple[int, int]]
) -> list[str]:
    """Stat-only change probe reusing scanned module stats (zero duplicate stat syscalls)."""
    changed: list[str] = []
    known = set(manifest)
    all_stats = dict(module_stats)
    for relpath in _canonical_relpaths():
        entry = _stat_entry(ROOT / relpath)
        if entry is not None:
            all_stats[relpath] = entry
        elif relpath in known:
            changed.append(relpath)
    for relpath, entry in all_stats.items():
        old = manifest.get(relpath)
        if old is None or old["size"] != entry[0] or old["mtime_ns"] != entry[1]:
            changed.append(relpath)
    for relpath in known:
        if relpath not in all_stats:
            changed.append(relpath)
    return sorted(set(changed))


def _stat_entry(path: Path) -> tuple[int, int] | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    return (stat.st_size, stat.st_mtime_ns)


def _build_manifest(paths: list[str]) -> dict[str, dict]:
    """Full content-hash manifest (slow path: reads every file)."""
    manifest: dict[str, dict] = {}
    for relpath in paths:
        entry = _stat_entry(ROOT / relpath)
        if entry is None:
            continue
        size, mtime_ns = entry
        try:
            sha = _sha_file(ROOT / relpath)
        except OSError:
            continue
        manifest[relpath] = {"sha": sha, "size": size, "mtime_ns": mtime_ns}
    return manifest


def _fast_changed(manifest: dict[str, dict], paths: list[str]) -> list[str]:
    """Stat-only change probe (no content reads): missing/new/size/mtime."""
    changed: list[str] = []
    known = set(manifest)
    for relpath in paths:
        entry = _stat_entry(ROOT / relpath)
        if entry is None:
            if relpath in known:
                changed.append(relpath)
            continue
        old = manifest.get(relpath)
        if old is None or old["size"] != entry[0] or old["mtime_ns"] != entry[1]:
            changed.append(relpath)
    for relpath in known:
        if relpath not in set(paths):
            changed.append(relpath)
    return sorted(set(changed))


def _confirm_changed(
    manifest: dict[str, dict], candidates: list[str]
) -> tuple[list[str], dict[str, dict]]:
    """Re-hash stat-dirty files; mtime-only touches without content change are clean."""
    changed: list[str] = []
    refreshed = dict(manifest)
    for relpath in candidates:
        path = ROOT / relpath
        entry = _stat_entry(path)
        if entry is None:
            if relpath in refreshed:
                del refreshed[relpath]
                changed.append(relpath)
            continue
        try:
            sha = _sha_file(path)
        except OSError:
            if relpath in refreshed:
                del refreshed[relpath]
                changed.append(relpath)
            continue
        old = refreshed.get(relpath)
        if old is None or old["sha"] != sha:
            changed.append(relpath)
        refreshed[relpath] = {"sha": sha, "size": entry[0], "mtime_ns": entry[1]}
    return sorted(set(changed)), refreshed


@contextmanager
def _locked(timeout_s: float = LOCK_TIMEOUT_S) -> Iterator[None]:
    """Mutual exclusion via atomic lock-dir creation (stale locks expire)."""
    INDEX_DIR.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            os.mkdir(LOCK_DIR)
            break
        except FileExistsError:
            try:
                age = time.time() - LOCK_DIR.stat().st_mtime
            except OSError:
                age = 0.0
            if age > LOCK_STALE_S:
                shutil.rmtree(LOCK_DIR, ignore_errors=True)
                continue
            if time.monotonic() > deadline:
                raise IndexLockedError(f"lock busy: {LOCK_DIR}") from None
            time.sleep(0.05)
    try:
        (LOCK_DIR / f"pid-{os.getpid()}").write_text(str(time.time()), encoding="utf-8")
        yield
    finally:
        shutil.rmtree(LOCK_DIR, ignore_errors=True)


def _file_imports(relpath: str, text: str, modules: list[str]) -> list[str]:
    """Target modules imported by one file (evidence for actual edges)."""
    found: set[str] = set()
    if relpath.endswith(".py"):
        try:
            tree = ast.parse(text)
        except SyntaxError:
            return []
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                if node.level or not node.module:
                    continue
                target = repo_graph.actual_module_for_dotted(node.module, modules)
                if target:
                    found.add(target)
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    target = repo_graph.actual_module_for_dotted(alias.name, modules)
                    if target:
                        found.add(target)
    elif relpath.endswith(".rs"):
        for line in text.splitlines():
            match = repo_graph.RS_USE_RE.match(line)
            if match:
                target = f"crates/{match.group(1).replace('_', '-')}"
                if target in modules:
                    found.add(target)
    return sorted(found)


def build_filemeta(manifest: dict[str, dict], modules: list[str]) -> dict[str, dict]:
    """Per-file derived cache powering incremental invalidation (no graph needed)."""
    meta: dict[str, dict] = {}
    for relpath in sorted(manifest):
        if relpath in _canonical_relpaths():
            continue
        module = repo_graph.owning_module(relpath, modules)
        if module is None:
            continue
        try:
            text = (ROOT / relpath).read_text(encoding="utf-8")
        except OSError:
            continue
        dotted: list[str] = []
        alias_targets: list[str] = []
        if relpath.endswith(".py"):
            try:
                _symbols, _local, alias_data = repo_graph.parse_python_symbols(relpath, text, [])
            except Exception:  # noqa: BLE001 - cache must never fail a refresh probe
                continue
            dotted = sorted({s["dotted"] for s in _symbols})
            alias_targets = sorted(set(alias_data["aliases"].values()))
        meta[relpath] = {
            "module": module,
            "is_test": repo_graph.is_test_file(relpath),
            "dotted": dotted,
            "alias_targets": alias_targets,
            "imports": _file_imports(relpath, text, modules),
        }
    return meta


def build_maps(graph: dict) -> dict:
    """O(1) secondary indexes with the exact query shapes of run_query (zero sets)."""
    by_qual: dict[str, dict] = {}
    by_name: dict[str, list[str]] = {}
    by_file: dict[str, list[str]] = {}
    by_module: dict[str, list[str]] = {}
    for symbol in graph.get("symbols", []):
        qual = symbol["qualified"]
        by_qual[qual] = symbol
        by_name.setdefault(symbol["name"], []).append(qual)
        by_file.setdefault(symbol["file"], []).append(qual)
        by_module.setdefault(symbol["module"], []).append(qual)
    for quals in list(by_name.values()) + list(by_file.values()) + list(by_module.values()):
        quals.sort()
    tests_by_module: dict[str, list[str]] = {}
    tests_by_target: dict[str, list[dict]] = {}
    for test in graph.get("tests", []):
        tests_by_module.setdefault(test["module"], []).append(test["path"])
        for target in test.get("targets", []):
            tests_by_target.setdefault(target, []).append(test)
        tests_by_target.setdefault(test["path"], []).append(test)
    for paths in tests_by_module.values():
        paths.sort()
    for rows in tests_by_target.values():
        rows.sort(key=lambda t: t["path"])
    module_by_id = {m["id"]: m for m in graph.get("modules", [])}
    file_by_path: dict[str, dict] = {}
    file_owner: dict[str, str] = {}
    files_by_owner: dict[str, list[str]] = {}
    for f in graph.get("files", []):
        path = f["path"]
        file_by_path[path] = f
        owner = f["owner"]
        file_owner[path] = owner
        files_by_owner.setdefault(owner, []).append(path)
    for paths in files_by_owner.values():
        paths.sort()
    owner_by_id = {o["id"]: o for o in graph.get("owners", [])}
    modules_by_owner: dict[str, list[str]] = {}
    for m in graph.get("modules", []):
        modules_by_owner.setdefault(m["owner"], []).append(m["id"])
    for mids in modules_by_owner.values():
        mids.sort()
    actual_deps_tmp: dict[str, list[str]] = {}
    for edge in graph.get("dependencies", []):
        if edge.get("kind") == "actual":
            actual_deps_tmp.setdefault(edge["to"], []).append(edge["from"])
    actual_dependents_by_mod = {k: sorted(set(v)) for k, v in actual_deps_tmp.items()}
    return {
        "by_qual": by_qual,
        "by_name": by_name,
        "by_file": by_file,
        "by_module": by_module,
        "tests_by_module": tests_by_module,
        "tests_by_target": tests_by_target,
        "module_by_id": module_by_id,
        "file_by_path": file_by_path,
        "file_owner": file_owner,
        "owner_by_id": owner_by_id,
        "modules_by_owner": modules_by_owner,
        "files_by_owner": files_by_owner,
        "actual_dependents_by_mod": actual_dependents_by_mod,
    }


def query_with_maps(payload: dict, kind: str, name: str) -> dict | list | None:
    """O(1) map-accelerated lookups; output shapes identical to repo_graph.run_query."""
    graph = payload["graph"]
    maps = payload["maps"]
    module_by_id = maps.get("module_by_id")
    if kind == "module":
        if isinstance(module_by_id, dict):
            return module_by_id.get(name)
        return repo_graph.query_module(graph, name)
    if kind == "file":
        file_by_path = maps.get("file_by_path")
        if isinstance(file_by_path, dict):
            return file_by_path.get(name)
        return repo_graph.query_file(graph, name)
    if kind == "symbol":
        by_qual = maps["by_qual"]
        if name in by_qual:
            return [by_qual[name]]
        return [by_qual[q] for q in maps["by_name"].get(name, [])]
    if kind == "owner":
        owner_by_id = maps.get("owner_by_id")
        if isinstance(owner_by_id, dict):
            owner = owner_by_id.get(name)
            if owner is None:
                return None
            return {
                **owner,
                "modules": maps.get("modules_by_owner", {}).get(name, []),
                "files": maps.get("files_by_owner", {}).get(name, []),
            }
        return repo_graph.query_owner(graph, name)
    if kind == "deps":
        module = (
            module_by_id.get(name)
            if isinstance(module_by_id, dict)
            else repo_graph.query_module(graph, name)
        )
        if module is None:
            return None
        return {
            "module": name,
            "declared": module["depends_on_declared"],
            "actual": module["depends_on_actual"],
        }
    if kind == "dependents":
        module = (
            module_by_id.get(name)
            if isinstance(module_by_id, dict)
            else repo_graph.query_module(graph, name)
        )
        if module is None:
            return None
        return {"module": name, "depended_on_by": module["depended_on_by"]}
    if kind == "contract":
        module = (
            module_by_id.get(name)
            if isinstance(module_by_id, dict)
            else repo_graph.query_module(graph, name)
        )
        if module is None:
            return None
        return {"module": name, "contract": module["contract"], "routes": module["route_keys"]}
    if kind == "tests":
        module = (
            module_by_id.get(name)
            if isinstance(module_by_id, dict)
            else repo_graph.query_module(graph, name)
        )
        if module is None:
            hits = query_with_maps(payload, "symbol", name)
            assert isinstance(hits, list)
            if hits:
                direct = sorted({t for s in hits for t in s["tests"]})
                tests_by_mod = maps["tests_by_module"]
                inherited = sorted({p for s in hits for p in tests_by_mod.get(s["module"], [])})
                return {"symbol": name, "tests": direct, "module_tests": inherited}
            file_by_path = maps.get("file_by_path")
            record = (
                file_by_path.get(name)
                if isinstance(file_by_path, dict)
                else repo_graph.query_file(graph, name)
            )
            if record is None:
                return None
            tests_by_target = maps.get("tests_by_target")
            if isinstance(tests_by_target, dict):
                seen_t: dict[str, dict] = {}
                for t in tests_by_target.get(name, []):
                    seen_t[t["path"]] = t
                hits_t = [seen_t[k] for k in sorted(seen_t)]
            else:
                hits_t = [
                    t for t in graph.get("tests", []) if t["path"] == name or name in t["targets"]
                ]
            return {"file": name, "tests": hits_t}
        return {
            "module": name,
            "tests": [t for t in graph.get("tests", []) if t["module"] == name],
        }
    return repo_graph.run_query(graph, kind, name)


def _write_sqlite_atomic(graph: dict, fingerprint: str, sqlite_path: Path) -> None:
    """Publish indexed SQLite tables atomically for O(log N) 10M-LOC queries."""
    tmp = sqlite_path.with_name(f"{sqlite_path.name}.tmp-{os.getpid()}")
    with contextlib.suppress(OSError):
        tmp.unlink()
    conn = sqlite3.connect(str(tmp))
    try:
        conn.executescript(
            """
            PRAGMA journal_mode = OFF;
            PRAGMA synchronous = OFF;
            CREATE TABLE meta (key TEXT PRIMARY KEY, val TEXT);
            CREATE TABLE owners (id TEXT PRIMARY KEY, data TEXT);
            CREATE TABLE modules (id TEXT PRIMARY KEY, owner TEXT, data TEXT);
            CREATE TABLE files (path TEXT PRIMARY KEY, module TEXT, owner TEXT, data TEXT);
            CREATE TABLE symbols (
                qualified TEXT PRIMARY KEY,
                name TEXT,
                file TEXT,
                module TEXT,
                data TEXT
            );
            CREATE TABLE tests (path TEXT PRIMARY KEY, module TEXT, data TEXT);
            CREATE TABLE test_targets (target TEXT, test_path TEXT);
            CREATE INDEX idx_mod_owner ON modules(owner);
            CREATE INDEX idx_files_mod ON files(module);
            CREATE INDEX idx_files_owner ON files(owner);
            CREATE INDEX idx_sym_name ON symbols(name);
            CREATE INDEX idx_sym_file ON symbols(file);
            CREATE INDEX idx_sym_mod ON symbols(module);
            CREATE INDEX idx_tests_mod ON tests(module);
            CREATE INDEX idx_tt_target ON test_targets(target);
            """
        )
        conn.execute("INSERT INTO meta VALUES (?, ?)", ("fingerprint", fingerprint))
        conn.executemany(
            "INSERT INTO owners VALUES (?, ?)",
            ((o["id"], json.dumps(o, separators=(",", ":"))) for o in graph.get("owners", [])),
        )
        conn.executemany(
            "INSERT INTO modules VALUES (?, ?, ?)",
            (
                (m["id"], m["owner"], json.dumps(m, separators=(",", ":")))
                for m in graph.get("modules", [])
            ),
        )
        conn.executemany(
            "INSERT INTO files VALUES (?, ?, ?, ?)",
            (
                (f["path"], f["module"], f["owner"], json.dumps(f, separators=(",", ":")))
                for f in graph.get("files", [])
            ),
        )
        conn.executemany(
            "INSERT INTO symbols VALUES (?, ?, ?, ?, ?)",
            (
                (
                    s["qualified"],
                    s["name"],
                    s["file"],
                    s["module"],
                    json.dumps(s, separators=(",", ":")),
                )
                for s in graph.get("symbols", [])
            ),
        )
        test_rows = []
        tt_rows = []
        for t in graph.get("tests", []):
            raw = json.dumps(t, separators=(",", ":"))
            test_rows.append((t["path"], t["module"], raw))
            tt_rows.append((t["path"], t["path"]))
            for tgt in t.get("targets", []):
                if tgt != t["path"]:
                    tt_rows.append((tgt, t["path"]))
        conn.executemany("INSERT INTO tests VALUES (?, ?, ?)", test_rows)
        conn.executemany("INSERT INTO test_targets VALUES (?, ?)", tt_rows)
        conn.commit()
    finally:
        conn.close()
    _atomic_replace(tmp, sqlite_path)


def query_sqlite(kind: str, name: str) -> object:
    """O(log N) query via `.repo_index/index.sqlite` when verified fresh, else `_SQLITE_MISS`."""
    sqlite_path = _sqlite_path()
    if not sqlite_path.is_file():
        return _SQLITE_MISS
    probe = freshness()
    if probe.get("status") != "READY":
        return _SQLITE_MISS
    fp = probe.get("fingerprint")
    try:
        conn = sqlite3.connect(f"file:{sqlite_path}?mode=ro", uri=True)
    except sqlite3.Error:
        return _SQLITE_MISS
    try:
        row = conn.execute("SELECT val FROM meta WHERE key = 'fingerprint'").fetchone()
        if not row or row[0] != fp:
            return _SQLITE_MISS
        if kind == "module":
            r = conn.execute("SELECT data FROM modules WHERE id = ?", (name,)).fetchone()
            return json.loads(r[0]) if r else None
        if kind == "file":
            r = conn.execute("SELECT data FROM files WHERE path = ?", (name,)).fetchone()
            return json.loads(r[0]) if r else None
        if kind == "symbol":
            r = conn.execute("SELECT data FROM symbols WHERE qualified = ?", (name,)).fetchone()
            if r:
                return [json.loads(r[0])]
            rows = conn.execute(
                "SELECT data FROM symbols WHERE name = ? ORDER BY qualified", (name,)
            ).fetchall()
            return [json.loads(row_i[0]) for row_i in rows]
        if kind == "owner":
            r = conn.execute("SELECT data FROM owners WHERE id = ?", (name,)).fetchone()
            if not r:
                return None
            owner = json.loads(r[0])
            mods = [
                x[0]
                for x in conn.execute("SELECT id FROM modules WHERE owner = ? ORDER BY id", (name,))
            ]
            fls = [
                x[0]
                for x in conn.execute(
                    "SELECT path FROM files WHERE owner = ? ORDER BY path", (name,)
                )
            ]
            return {**owner, "modules": mods, "files": fls}
        if kind in ("deps", "dependents", "contract"):
            r = conn.execute("SELECT data FROM modules WHERE id = ?", (name,)).fetchone()
            if not r:
                return None
            m = json.loads(r[0])
            if kind == "deps":
                return {
                    "module": name,
                    "declared": m["depends_on_declared"],
                    "actual": m["depends_on_actual"],
                }
            if kind == "dependents":
                return {"module": name, "depended_on_by": m["depended_on_by"]}
            return {"module": name, "contract": m["contract"], "routes": m["route_keys"]}
        if kind == "tests":
            mr = conn.execute("SELECT id FROM modules WHERE id = ?", (name,)).fetchone()
            if mr is not None:
                rows = conn.execute(
                    "SELECT data FROM tests WHERE module = ? ORDER BY path", (name,)
                ).fetchall()
                return {"module": name, "tests": [json.loads(r[0]) for r in rows]}
            sym_rows = query_sqlite("symbol", name)
            if sym_rows is _SQLITE_MISS:
                return _SQLITE_MISS
            if isinstance(sym_rows, list) and sym_rows:
                direct = sorted({t for s in sym_rows for t in s["tests"]})
                mods = sorted({s["module"] for s in sym_rows})
                placeholders = ",".join("?" for _ in mods)
                sql_mod = (
                    "SELECT DISTINCT path FROM tests "
                    f"WHERE module IN ({placeholders}) ORDER BY path"
                )
                inherited = [x[0] for x in conn.execute(sql_mod, mods)]
                return {"symbol": name, "tests": direct, "module_tests": inherited}
            fr = conn.execute("SELECT path FROM files WHERE path = ?", (name,)).fetchone()
            if fr is None:
                return None
            rows = conn.execute(
                "SELECT DISTINCT t.path, t.data FROM tests t "
                "JOIN test_targets tt ON tt.test_path = t.path "
                "WHERE tt.target = ? ORDER BY t.path",
                (name,),
            ).fetchall()
            return {"file": name, "tests": [json.loads(r[1]) for r in rows]}
        return _SQLITE_MISS
    except (sqlite3.Error, ValueError):
        return _SQLITE_MISS
    finally:
        conn.close()


def _expected_roots(modules: list[str]) -> list[str]:
    """Module roots (submodules excluded) as discovered from the tree."""
    return sorted(
        m
        for m in modules
        if repo_graph.owning_parent_module(m, [x for x in modules if x != m]) is None
    )


def _payload_has_sets(node: object) -> bool:
    if isinstance(node, (set, frozenset)):
        return True
    if isinstance(node, dict):
        return any(_payload_has_sets(v) for v in node.values())
    if isinstance(node, (list, tuple)):
        return any(_payload_has_sets(v) for v in node)
    return False


def _save_lookup(payload: dict) -> None:
    if _payload_has_sets(payload):
        raise IndexError("lookup payload must not contain sets (determinism)")
    tmp = LOOKUP_FILE.with_name(f"{LOOKUP_FILE.name}.tmp-{os.getpid()}")
    with open(tmp, "wb") as handle:
        pickle.dump(payload, handle, protocol=PICKLE_PROTOCOL)
    _atomic_replace(tmp, LOOKUP_FILE)


def _load_lookup() -> dict | None:
    cache_key = (LOOKUP_FILE, STATE_FILE)
    try:
        st = LOOKUP_FILE.stat()
    except OSError:
        _LOOKUP_MEMO.pop(cache_key, None)
        return None
    cached = _LOOKUP_MEMO.get(cache_key)
    if cached is not None and cached[0] == st.st_size and cached[1] == st.st_mtime_ns:
        return cached[2]
    try:
        with open(LOOKUP_FILE, "rb") as handle:
            payload = pickle.load(handle)  # noqa: S301 - own regenerable cache file
    except (OSError, ValueError, EOFError, pickle.UnpicklingError):
        _LOOKUP_MEMO.pop(cache_key, None)
        return None
    if not isinstance(payload, dict) or "graph" not in payload or "maps" not in payload:
        _LOOKUP_MEMO.pop(cache_key, None)
        return None
    _LOOKUP_MEMO[cache_key] = (st.st_size, st.st_mtime_ns, payload)
    return payload


def _state_fingerprint(state: dict) -> str:
    core = {k: v for k, v in state.items() if k not in ("status", "fingerprint")}
    return _sha_bytes(json.dumps(core, sort_keys=True).encode("utf-8"))


def _stored_fingerprint(state: dict | list | None) -> str | None:
    """Fingerprint recorded in state (None when state is missing/corrupt)."""
    return state.get("fingerprint") if isinstance(state, dict) else None


def _validate_incremental_slice(graph: dict, touched: list[str], disk_root: Path) -> list[str]:
    """O(changed) consistency proof for incremental updates (touched files + ids)."""
    errors: list[str] = []
    if graph.get("schema_version") != repo_graph.SCHEMA_VERSION:
        errors.append("schema_version mismatch")
    mod_ids = {m["id"] for m in graph.get("modules", [])}
    file_paths = {f["path"] for f in graph.get("files", [])}
    sym_quals = {s["qualified"] for s in graph.get("symbols", [])}
    if len(mod_ids) != len(graph.get("modules", [])):
        errors.append("duplicate module id")
    if len(file_paths) != len(graph.get("files", [])):
        errors.append("duplicate file path")
    if len(sym_quals) != len(graph.get("symbols", [])):
        errors.append("duplicate symbol qualified id")
    touched_set = set(touched)
    file_lines: dict[str, list[str]] = {}
    for rel in touched_set:
        p = disk_root / rel
        if not p.is_file():
            errors.append(f"touched file missing on disk: {rel}")
            continue
        try:
            file_lines[rel] = p.read_text(encoding="utf-8").splitlines()
        except OSError:
            errors.append(f"cannot read touched file: {rel}")
    for sym in graph.get("symbols", []):
        f = sym.get("file", "")
        if f in file_lines:
            lines = file_lines[f]
            ln = sym.get("line", 0)
            if not isinstance(ln, int) or ln < 1 or ln > len(lines):
                errors.append(f"broken line {ln!r} in {f}")
            elif sym.get("name", "") not in lines[ln - 1]:
                errors.append(f"symbol {sym.get('qualified')!r} missing on {f}:{ln}")
    return errors


def _publish(
    graph: dict,
    manifest: dict,
    filemeta: dict,
    mode: str,
    *,
    touched: list[str] | None = None,
) -> dict:
    """Validate then atomically publish graph + warm index + sqlite. Raises IndexError."""
    if mode == "incremental" and touched is not None:
        errors = _validate_incremental_slice(graph, touched, ROOT)
    else:
        errors = validate_graph(graph, ROOT)
    if errors:
        raise IndexError(f"patched graph invalid: {errors[0]} ({len(errors)} total)")
    maps = build_maps(graph)
    payload = {"graph": graph, "maps": maps}
    if _payload_has_sets(payload):
        raise IndexError("lookup payload must not contain sets (determinism)")

    pid = os.getpid()
    graph_text = json.dumps(graph, indent=2, sort_keys=True) + "\n"
    graph_lf_bytes = graph_text.encode("utf-8")
    write_graph_needed = True
    graph_newline = "\n"
    if repo_graph.GRAPH_PATH.is_file():
        try:
            existing_raw = repo_graph.GRAPH_PATH.read_bytes()
            if _normalized_bytes(existing_raw) == graph_lf_bytes:
                write_graph_needed = False
            elif b"\r\n" in existing_raw:
                graph_newline = "\r\n"
        except OSError:
            pass
    graph_tmp = repo_graph.GRAPH_PATH.with_name(f"{repo_graph.GRAPH_PATH.name}.tmp-{pid}")
    manifest_tmp = MANIFEST_FILE.with_name(f"{MANIFEST_FILE.name}.tmp-{pid}")
    filemeta_tmp = FILEMETA_FILE.with_name(f"{FILEMETA_FILE.name}.tmp-{pid}")
    lookup_tmp = LOOKUP_FILE.with_name(f"{LOOKUP_FILE.name}.tmp-{pid}")
    state_tmp = STATE_FILE.with_name(f"{STATE_FILE.name}.tmp-{pid}")
    tmps = (graph_tmp, manifest_tmp, filemeta_tmp, lookup_tmp, state_tmp)
    try:
        if write_graph_needed:
            graph_tmp.write_text(graph_text, encoding="utf-8", newline=graph_newline)
        manifest_tmp.write_text(
            json.dumps(manifest, separators=(",", ":"), sort_keys=True),
            encoding="utf-8",
            newline="\n",
        )
        filemeta_tmp.write_text(
            json.dumps(filemeta, separators=(",", ":"), sort_keys=True),
            encoding="utf-8",
            newline="\n",
        )
        with open(lookup_tmp, "wb") as handle:
            pickle.dump(payload, handle, protocol=PICKLE_PROTOCOL)
        modules = [m["id"] for m in graph.get("modules", [])]
        # Promote graph + lookup first so their final stat() identities enter state.json
        if write_graph_needed:
            _atomic_replace(graph_tmp, repo_graph.GRAPH_PATH)
        _atomic_replace(manifest_tmp, MANIFEST_FILE)
        _atomic_replace(filemeta_tmp, FILEMETA_FILE)
        _atomic_replace(lookup_tmp, LOOKUP_FILE)
        g_entry = _stat_entry(repo_graph.GRAPH_PATH)
        l_entry = _stat_entry(LOOKUP_FILE)
        state = {
            "index_version": INDEX_VERSION,
            "schema_version": repo_graph.SCHEMA_VERSION,
            "generator_sha": _sha_file(TOOLS_DIR / "repo_graph.py"),
            "inputs_hash": graph["inputs_hash"],
            "manifest_sha": _sha_bytes(json.dumps(manifest, sort_keys=True).encode("utf-8")),
            "graph_sha": _sha_bytes(graph_lf_bytes),
            "modules": modules,
            "roots": _expected_roots(modules),
            "canonical_stats": _canonical_stats(),
            "graph_stat": [g_entry[0], g_entry[1]] if g_entry else None,
            "lookup_stat": [l_entry[0], l_entry[1]] if l_entry else None,
            "mode": mode,
            "status": "READY",
        }
        state["fingerprint"] = _state_fingerprint(state)
        state_tmp.write_text(
            json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="\n"
        )
        _atomic_replace(state_tmp, STATE_FILE)
        _write_sqlite_atomic(graph, state["fingerprint"], _sqlite_path())
        _invalidate_memos()
        reread = _read_json(STATE_FILE)
        if not isinstance(reread, dict) or _state_fingerprint(reread) != state["fingerprint"]:
            raise IndexError("post-publish state verification failed")
        return state
    finally:
        for tmp in tmps:
            if tmp.exists():
                with contextlib.suppress(OSError):
                    tmp.unlink()


def _full_rebuild(modules_hint: list[str]) -> tuple[dict, dict, dict, str]:
    graph, filemeta, _timing = repo_graph.build_graph_with_filemeta()
    modules = [m["id"] for m in graph["modules"]]
    _ = modules_hint
    manifest = _build_manifest(_manifest_paths(modules))
    return graph, manifest, filemeta, "full"


def _patch_incremental(
    graph: dict,
    manifest: dict[str, dict],
    filemeta: dict[str, dict],
    changed: list[str],
) -> tuple[dict, dict, dict, str]:
    """Surgical patch for source-only changes under known modules (else FULL)."""
    modules = [m["id"] for m in graph["modules"]]
    if repo_graph.discover_module_roots() != _expected_roots(modules):
        raise _NeedsFullError("module roots changed")
    for relpath in changed:
        if relpath in _canonical_relpaths():
            raise _NeedsFullError(f"canonical input changed: {relpath}")
        if repo_graph.owning_module(relpath, modules) is None and (ROOT / relpath).exists():
            raise _NeedsFullError(f"path outside known modules: {relpath}")

    policy = json.loads(repo_graph.POLICY_PATH.read_text(encoding="utf-8"))
    rules = [r for r in policy.get("rules", []) if isinstance(r, dict)]
    retention_files = json.loads(repo_graph.RETENTION_PATH.read_text(encoding="utf-8")).get(
        "files", {}
    )
    mod_info = {m["id"]: m for m in graph["modules"]}

    # `changed` mixes added/modified/deleted; disk state separates them
    # (the manifest passed in is already pruned, so membership proves nothing).
    deleted = sorted(p for p in changed if not (ROOT / p).is_file())
    touched = sorted(p for p in changed if (ROOT / p).is_file())
    changed_set = set(changed)

    before_dotted: set[str] = set()
    for relpath in touched + deleted:
        before_dotted.update(filemeta.get(relpath, {}).get("dotted", []))

    kept = [n for n in graph.get("unresolved", []) if n.get("ref") not in changed_set]
    recorder = repo_graph.UnresolvedNotes(repo_graph.unresolved_cap())
    recorder.kept = kept
    notes = kept

    def note(kind: str, ref: str, reason: str) -> None:
        recorder.note(kind, ref, reason)

    # Files: drop deleted/touched, re-add touched.
    files = [f for f in graph["files"] if f["path"] not in changed_set]
    for relpath in touched:
        mid = repo_graph.owning_module(relpath, modules)
        assert mid is not None
        info = mod_info[mid]
        is_test = repo_graph.is_test_file(relpath)
        record: dict = {"path": relpath, "module": mid, "is_test": is_test}
        if is_test:
            record.update(
                {
                    "owner": info["owner"],
                    "domain": info["domain"],
                    "language": info["language"],
                    "owner_source": info["owner_source"],
                    "retention_state": None,
                }
            )
        else:
            rule_id, domain, language = repo_graph.classify(relpath, rules)
            if rule_id is not None:
                record.update(
                    {
                        "owner": rule_id,
                        "domain": domain,
                        "language": language or "UNKNOWN",
                        "owner_source": "policy",
                    }
                )
            elif info["owner_source"] != "unknown":
                record.update(
                    {
                        "owner": info["owner"],
                        "domain": info["domain"],
                        "language": info["language"],
                        "owner_source": info["owner_source"],
                    }
                )
            else:
                note("owner-unknown", relpath, "no policy rule and module owner unknown")
                record.update(
                    {
                        "owner": "UNKNOWN",
                        "domain": "UNKNOWN",
                        "language": "UNKNOWN",
                        "owner_source": "unknown",
                    }
                )
            record["retention_state"] = retention_files.get(relpath, {}).get("state")
        files.append(record)
    files.sort(key=lambda f: f["path"])
    known_files = {f["path"] for f in files}

    # Symbols: drop quals of changed files, parse touched files.
    dropped_quals = {s["qualified"] for s in graph["symbols"] if s["file"] in changed_set}
    symbols = [s for s in graph["symbols"] if s["qualified"] not in dropped_quals]
    fresh_alias: dict[str, dict] = {}
    fresh_local: dict[str, dict[str, str]] = {}
    after_dotted: set[str] = set(before_dotted)
    for relpath in touched:
        try:
            text = (ROOT / relpath).read_text(encoding="utf-8")
        except OSError:
            note("file-unreadable", relpath, "cannot read file")
            continue
        record = next(f for f in files if f["path"] == relpath)
        if relpath.endswith(".py"):
            found, local, alias_data = repo_graph.parse_python_symbols(relpath, text, notes)
            fresh_alias[relpath] = alias_data
            fresh_local[relpath] = local
        elif relpath.endswith(".rs"):
            found = repo_graph.parse_rust_symbols(relpath, text.splitlines())
        else:
            found = repo_graph.parse_slint_symbols(relpath, text.splitlines())
        for symbol in found:
            symbol["module"] = record["module"]
            symbol["language"] = record["language"]
            symbol["calls"] = []
            symbol["called_by"] = []
            symbol["callers_complete"] = relpath.endswith(".py")
            symbol["tests"] = []
            symbols.append(symbol)
            after_dotted.add(symbol["dotted"])
    symbols.sort(key=lambda s: s["qualified"])

    # filemeta refresh for touched/deleted.
    filemeta = dict(filemeta)
    for relpath in deleted:
        filemeta.pop(relpath, None)
    for relpath in touched:
        record = next(f for f in files if f["path"] == relpath)
        try:
            text = (ROOT / relpath).read_text(encoding="utf-8")
        except OSError:
            filemeta.pop(relpath, None)
            continue
        dotted = sorted({s["dotted"] for s in symbols if s["file"] == relpath})
        alias_targets: list[str] = []
        if relpath in fresh_alias:
            alias_targets = sorted(set(fresh_alias[relpath]["aliases"].values()))
        elif relpath.endswith(".py"):
            try:
                _s, _l, alias_data = repo_graph.parse_python_symbols(relpath, text, [])
                alias_targets = sorted(set(alias_data["aliases"].values()))
            except Exception:  # noqa: BLE001 - stale cache entry is safer than a crash
                alias_targets = filemeta.get(relpath, {}).get("alias_targets", [])
        filemeta[relpath] = {
            "module": record["module"],
            "is_test": record["is_test"],
            "dotted": dotted,
            "alias_targets": alias_targets,
            "imports": _file_imports(relpath, text, modules),
        }

    # Calls: recompute touched py files + reverse-affected callers.
    by_qual = {s["qualified"]: s for s in symbols}
    by_dotted = {s["dotted"]: s["qualified"] for s in symbols}
    recompute: set[str] = set()
    for relpath in touched:
        if relpath.endswith(".py"):
            recompute.add(relpath)
    for relpath, meta in filemeta.items():
        if relpath in recompute or not relpath.endswith(".py"):
            continue
        if set(meta.get("alias_targets", [])) & after_dotted:
            recompute.add(relpath)
    # Parse alias data for reverse-affected files (touched already have it).
    for relpath in sorted(recompute):
        if relpath in fresh_alias:
            continue
        try:
            text = (ROOT / relpath).read_text(encoding="utf-8")
            _s, local, alias_data = repo_graph.parse_python_symbols(relpath, text, notes)
        except OSError:
            continue
        fresh_alias[relpath] = alias_data
        fresh_local[relpath] = local
    for relpath in sorted(recompute):
        for caller, targets in repo_graph.resolve_file_calls(
            by_dotted, fresh_alias[relpath], fresh_local[relpath]
        ).items():
            if caller in by_qual:
                by_qual[caller]["calls"] = targets
    repo_graph.rebuild_called_by(symbols)

    # Tests for affected modules.
    affected = sorted(
        {
            mid
            for p in touched + deleted
            for mid in [repo_graph.owning_module(p, modules)]
            if mid is not None
        }
    )
    tests = [t for t in graph["tests"] if t["module"] not in set(affected)]
    for record in sorted(files, key=lambda f: f["path"]):
        if record["module"] not in set(affected) or not record["is_test"]:
            continue
        targets, granularity = repo_graph.test_targets(
            record["path"], record["module"], known_files
        )
        tests.append(
            {
                "path": record["path"],
                "module": record["module"],
                "targets": targets,
                "granularity": granularity,
            }
        )
    tests.sort(key=lambda t: t["path"])
    file_test_map: dict[str, list[str]] = {}
    for test in tests:
        for target in test["targets"]:
            file_test_map.setdefault(target, []).append(test["path"])
    affected_set = set(affected)
    for symbol in symbols:
        if symbol["module"] in affected_set:
            symbol["tests"] = sorted(file_test_map.get(symbol["file"], []))

    # Actual edges for affected modules (declared unchanged: no canonical change).
    actual: dict[str, set[str]] = {}
    evidence: dict[tuple[str, str], set[str]] = {}
    for relpath, meta in filemeta.items():
        if meta.get("is_test"):
            continue
        source = meta["module"]
        if source not in affected_set:
            continue
        for target in meta.get("imports", []):
            if target != source and target in modules:
                actual.setdefault(source, set()).add(target)
                evidence.setdefault((source, target), set()).add(relpath)
    dependencies = [
        e
        for e in graph["dependencies"]
        if not (e["from"] in affected_set and e["kind"] == "actual")
    ]
    for module in mod_info.values():
        if module["id"] not in affected_set:
            continue
        for dep in sorted(actual.get(module["id"], set())):
            dependencies.append(
                {
                    "from": module["id"],
                    "to": dep,
                    "kind": "actual",
                    "sources": sorted(evidence.get((module["id"], dep), [])),
                }
            )
    dependencies.sort(key=lambda d: (d["from"], d["to"], d["kind"]))

    depended_on_by: dict[str, set[str]] = {mid: set() for mid in modules}
    for edge in dependencies:
        if edge["to"] in depended_on_by:
            depended_on_by[edge["to"]].add(edge["from"])
    drift: list[dict] = []
    for module in [mod_info[mid] for mid in modules]:
        actual_set = (
            actual.get(module["id"], set())
            if module["id"] in affected_set
            else set(module["depends_on_actual"])
        )
        for dep in sorted(actual_set - set(module["depends_on_declared"])):
            drift.append({"from": module["id"], "to": dep, "kind": "actual-without-declared"})
        for dep in sorted(set(module["depends_on_declared"]) - actual_set):
            drift.append({"from": module["id"], "to": dep, "kind": "declared-without-actual"})
    drift.sort(key=lambda d: (d["from"], d["to"], d["kind"]))

    module_records = []
    for module in [mod_info[mid] for mid in modules]:
        record = dict(module)
        if module["id"] in affected_set:
            record["files"] = sorted(f["path"] for f in files if f["module"] == module["id"])
            record["depends_on_actual"] = sorted(actual.get(module["id"], set()))
        record["depended_on_by"] = sorted(depended_on_by[module["id"]])
        module_records.append(record)

    validators = sorted(
        (
            {"path": p.relative_to(ROOT).as_posix(), "scope": "repo"}
            for p in TOOLS_DIR.glob("validate_*.py")
        ),
        key=lambda v: v["path"],
    )

    entity_count, relationship_count = repo_graph.graph_counts(
        len(graph["domains"]),
        len(graph["owners"]),
        len(graph["languages"]),
        module_records,
        files,
        symbols,
        tests,
        validators,
    )
    patched = {
        "schema_version": graph["schema_version"],
        "repository": graph["repository"],
        "inputs_hash": graph["inputs_hash"],
        "entity_count": entity_count,
        "relationship_count": relationship_count,
        "domains": graph["domains"],
        "owners": graph["owners"],
        "languages": graph["languages"],
        "modules": sorted(module_records, key=lambda m: m["id"]),
        "files": files,
        "symbols": symbols,
        "dependencies": dependencies,
        "drift": drift,
        "tests": tests,
        "validators": validators,
        "unresolved": sorted(recorder.record(), key=lambda u: (u["kind"], u["ref"])),
    }
    return patched, manifest, filemeta, "incremental"


class _NeedsFullError(Exception):
    """Incremental case not proven safe — caller falls back to full rebuild."""


def refresh(*, full: bool = False) -> dict:
    """Detect changes and publish an updated index (atomic, locked)."""
    with _locked():
        INDEX_DIR.mkdir(parents=True, exist_ok=True)
        state = _read_json(STATE_FILE)
        manifest = _read_json(MANIFEST_FILE)
        filemeta = _read_json(FILEMETA_FILE)
        have_index = (
            isinstance(state, dict)
            and isinstance(manifest, dict)
            and isinstance(filemeta, dict)
            and LOOKUP_FILE.is_file()
        )
        graph = None
        if repo_graph.GRAPH_PATH.is_file():
            try:
                graph = repo_graph.load_graph()
            except (OSError, ValueError, repo_graph.GraphError):
                graph = None
        if not full and have_index and graph is not None:
            assert isinstance(manifest, dict) and isinstance(filemeta, dict)
            modules = [m["id"] for m in graph["modules"]]
            if repo_graph.discover_module_roots() != _expected_roots(modules):
                full = True
            else:
                try:
                    graph_sha = _normalized_file_sha(repo_graph.GRAPH_PATH)
                except OSError:
                    graph_sha = None
                state_ok = (
                    isinstance(state, dict)
                    and _state_fingerprint(state) == state.get("fingerprint")
                    and graph.get("inputs_hash") == state.get("inputs_hash")
                    and graph_sha == state.get("graph_sha")
                )
                mod_stats = _scan_module_stats(modules)
                candidates = _fast_changed_from_stats(manifest, mod_stats)
                if not candidates and state_ok:
                    payload = _load_lookup()
                    if payload is not None:
                        return {
                            "status": "READY",
                            "mode": "noop",
                            "fingerprint": _stored_fingerprint(state),
                        }
                    graph, manifest, filemeta, mode = _full_rebuild(modules)
                    return _publish(graph, manifest, filemeta, "recover")
                if not candidates:
                    graph, manifest, filemeta, mode = _full_rebuild(modules)
                    return _publish(graph, manifest, filemeta, "recover")
                changed, refreshed_manifest = _confirm_changed(manifest, candidates)
                if not changed and state_ok:
                    _write_json_atomic(MANIFEST_FILE, refreshed_manifest, compact=True)
                    return {
                        "status": "READY",
                        "mode": "stat-only",
                        "fingerprint": _stored_fingerprint(state),
                    }
                if not changed:
                    graph, manifest, filemeta, mode = _full_rebuild(modules)
                    return _publish(graph, manifest, filemeta, "recover")
                try:
                    graph, manifest, filemeta, mode = _patch_incremental(
                        graph, refreshed_manifest, filemeta, changed
                    )
                except _NeedsFullError as needs:
                    graph, manifest, filemeta, mode = _full_rebuild(modules)
                    mode = f"full ({needs})"
                    return _publish(graph, manifest, filemeta, mode)
                touched_files = sorted(p for p in changed if (ROOT / p).is_file())
                return _publish(graph, manifest, filemeta, mode, touched=touched_files)
        modules_hint = [m["id"] for m in graph["modules"]] if graph else []
        graph, manifest, filemeta, mode = _full_rebuild(modules_hint)
        return _publish(graph, manifest, filemeta, mode if full else "initial")


def freshness() -> dict:
    """Read-only freshness probe (never mutates): READY/STALE/REBUILD_REQUIRED/INVALID."""
    state = _read_json_cached(STATE_FILE)
    manifest = _read_json_cached(MANIFEST_FILE)
    if (
        not isinstance(state, dict)
        or not isinstance(manifest, dict)
        or not LOOKUP_FILE.is_file()
        or not repo_graph.GRAPH_PATH.is_file()
    ):
        return {"status": "INVALID", "reason": "index files missing"}
    if _state_fingerprint(state) != state.get("fingerprint"):
        return {"status": "INVALID", "reason": "state fingerprint mismatch"}
    modules = state.get("modules")
    roots = state.get("roots")
    if isinstance(modules, list) and isinstance(roots, list):
        if state.get("canonical_stats") != _canonical_stats():
            try:
                cur_inputs = repo_graph._canonical_inputs_hash()
            except OSError:
                return {"status": "REBUILD_REQUIRED", "reason": "canonical input unreadable"}
            if cur_inputs != state.get("inputs_hash"):
                return {"status": "REBUILD_REQUIRED", "reason": "graph/inputs_hash drift"}
        g_entry = _stat_entry(repo_graph.GRAPH_PATH)
        g_list = [g_entry[0], g_entry[1]] if g_entry else None
        if g_list != state.get("graph_stat"):
            try:
                graph_sha = _normalized_file_sha(repo_graph.GRAPH_PATH)
            except OSError:
                return {"status": "INVALID", "reason": "graph unreadable"}
            if graph_sha != state.get("graph_sha"):
                return {"status": "INVALID", "reason": "graph file changed under index"}
        if repo_graph.discover_module_roots() != roots:
            return {"status": "REBUILD_REQUIRED", "reason": "module roots changed"}
        l_entry = _stat_entry(LOOKUP_FILE)
        l_list = [l_entry[0], l_entry[1]] if l_entry else None
        if l_list != state.get("lookup_stat"):
            return {"status": "INVALID", "reason": "warm lookup payload corrupt"}
        candidates = _fast_changed_from_stats(manifest, _scan_module_stats(modules))
        if candidates:
            canonical_hit = [c for c in candidates if c in _canonical_relpaths()]
            if canonical_hit:
                return {
                    "status": "REBUILD_REQUIRED",
                    "reason": f"canonical inputs changed: {canonical_hit[:3]}",
                }
            return {"status": "STALE", "reason": f"{len(candidates)} source file(s) changed"}
        return {"status": "READY", "fingerprint": state.get("fingerprint")}

    try:
        graph = repo_graph.load_graph()
    except (OSError, ValueError, repo_graph.GraphError):
        return {"status": "INVALID", "reason": "graph unreadable"}
    if graph.get("inputs_hash") != state.get("inputs_hash"):
        return {"status": "REBUILD_REQUIRED", "reason": "graph/inputs_hash drift"}
    modules_list = [m["id"] for m in graph.get("modules", [])]
    if repo_graph.discover_module_roots() != _expected_roots(modules_list):
        return {"status": "REBUILD_REQUIRED", "reason": "module roots changed"}
    candidates = _fast_changed(manifest, _manifest_paths(modules_list))
    if candidates:
        canonical_hit = [c for c in candidates if c in _canonical_relpaths()]
        if canonical_hit:
            return {
                "status": "REBUILD_REQUIRED",
                "reason": f"canonical inputs changed: {canonical_hit[:3]}",
            }
        return {"status": "STALE", "reason": f"{len(candidates)} source file(s) changed"}
    payload = _load_lookup()
    if payload is None:
        return {"status": "INVALID", "reason": "warm lookup payload corrupt"}
    try:
        graph_sha = _normalized_file_sha(repo_graph.GRAPH_PATH)
    except OSError:
        return {"status": "INVALID", "reason": "graph unreadable"}
    if graph_sha != state.get("graph_sha"):
        return {"status": "INVALID", "reason": "graph file changed under index"}
    return {"status": "READY", "fingerprint": state.get("fingerprint")}


def ensure_fresh() -> dict:
    """Serve path: verify freshness, refresh when permitted, else fail closed."""
    probe = freshness()
    if probe["status"] == "READY":
        payload = _load_lookup()
        if payload is not None:
            return payload
    result = refresh()
    payload = _load_lookup()
    if payload is None:
        raise IndexError(f"refresh {result} produced no warm payload")
    _ = result
    return payload


def self_check() -> list[str]:
    """Consistency of graph + warm payload + state (read-only)."""
    errors: list[str] = []
    probe = freshness()
    if probe["status"] != "READY":
        # Never validate stale data as if it were fresh: report, don't serve.
        return [f"stale: {probe}"]
    payload = _load_lookup()
    if payload is None:
        return ["payload corrupt"]
    errors.extend(f"graph: {e}" for e in validate_graph(payload["graph"], ROOT))
    try:
        disk_graph = repo_graph.load_graph()
    except (OSError, ValueError, repo_graph.GraphError) as exc:
        return [f"graph unreadable: {exc}"]
    if _sha_bytes(json.dumps(payload["graph"], sort_keys=True).encode()) != _sha_bytes(
        json.dumps(disk_graph, sort_keys=True).encode()
    ):
        errors.append("payload graph differs from docs/repo_graph.json")
    if _payload_has_sets(payload):
        errors.append("payload contains sets (nondeterministic pickle)")
    for kind, name in (
        ("module", "src/broker"),
        ("symbol", "BrokerRegistry"),
        ("deps", "src/strategy"),
        ("tests", "src/broker"),
    ):
        if query_with_maps(payload, kind, name) != repo_graph.run_query(
            payload["graph"], kind, name
        ):
            errors.append(f"map query diverges for {kind}:{name}")
    return errors


def benchmark() -> dict:
    """Phase-1 vs Phase-2 timings (actual measurements, no claims)."""
    out: dict = {}
    started = time.perf_counter()
    graph = repo_graph.load_graph()
    out["phase1_cold_load_ms"] = round((time.perf_counter() - started) * 1000, 2)
    started = time.perf_counter()
    payload = _load_lookup()
    out["phase2_warm_load_ms"] = (
        round((time.perf_counter() - started) * 1000, 2) if payload else None
    )
    queries = [
        ("module", "05_strategy/strategy"),
        ("file", "src/broker/registry.py"),
        ("symbol", "BrokerRegistry"),
        ("owner", "PYTHON_STRATEGY"),
        ("deps", "08_execution/execution"),
        ("dependents", "01_core/core"),
        ("tests", "09_broker/broker"),
        ("contract", "05_strategy/strategy"),
    ]
    phase1: dict[str, float] = {}
    phase2: dict[str, float] = {}
    for kind, name in queries:
        phase1[kind] = round(repo_graph.lookup_timed(graph, kind, name) / 1000, 4)
        if payload:
            started = time.perf_counter()
            for _ in range(1000):
                query_with_maps(payload, kind, name)
            phase2[kind] = round((time.perf_counter() - started), 4)
    out["phase1_warm_lookup_ms_per_1000"] = phase1
    out["phase2_warm_lookup_ms_per_1000"] = phase2
    started = time.perf_counter()
    repo_graph.build_graph()
    out["phase1_full_rebuild_ms"] = round((time.perf_counter() - started) * 1000, 1)
    return out


def _unknown_result(kind: str, name: str, reason: str) -> dict:
    return {
        "status": "UNKNOWN",
        "kind": kind,
        "name": name,
        "result": None,
        "source": "unavailable",
        "reason": reason,
    }


def _resolved_result(
    kind: str, name: str, result: dict | list, source: str, reason: str = ""
) -> dict:
    return {
        "status": "RESOLVED",
        "kind": kind,
        "name": name,
        "result": result,
        "source": source,
        "reason": reason,
    }


def _load_last_good() -> tuple[dict, dict[str, dict], dict[str, dict], dict] | None:
    """Load last-known-good index artifacts if self-consistent (never mutates disk)."""
    state = _read_json(STATE_FILE)
    manifest = _read_json(MANIFEST_FILE)
    filemeta = _read_json(FILEMETA_FILE)
    if (
        not isinstance(state, dict)
        or state.get("status") != "READY"
        or _state_fingerprint(state) != state.get("fingerprint")
        or not isinstance(manifest, dict)
        or not isinstance(filemeta, dict)
    ):
        return None
    payload = _load_lookup()
    if payload is None:
        return None
    return state, manifest, filemeta, payload


def _collect_dirty_delta(manifest: dict[str, dict], indexed_modules: list[str]) -> dict:
    """Read-only diff between disk and last-good manifest (includes added/renamed/deleted)."""
    all_modules = sorted(set(indexed_modules) | set(repo_graph.discover_module_roots()))
    live_paths = _manifest_paths(all_modules)
    candidates = _fast_changed(manifest, live_paths)
    changed_list, _ = _confirm_changed(manifest, candidates)
    changed_set = set(changed_list)
    canonical_set = set(_canonical_relpaths())
    deleted = {p for p in changed_set if not (ROOT / p).is_file()}
    modified = {p for p in changed_set if p in manifest and (ROOT / p).is_file()}
    added = {p for p in changed_set if p not in manifest and (ROOT / p).is_file()}
    return {
        "all_modules": all_modules,
        "changed_set": changed_set,
        "deleted": deleted,
        "modified": modified,
        "added": added,
        "canonical_changed": changed_set & canonical_set,
    }


def _load_live_canonical(canonical_changed: set[str]) -> tuple[dict, dict, str | None]:
    """Validate any changed canonical files and load rules/retention/routes safely."""
    rules: list[dict] = []
    retention_files: dict = {}
    routes_error: str | None = None
    try:
        policy_data = json.loads(repo_graph.POLICY_PATH.read_text(encoding="utf-8"))
        if not isinstance(policy_data, dict):
            return {}, {}, "docs/ownership_policy.json is not a JSON object"
        rules = [r for r in policy_data.get("rules", []) if isinstance(r, dict)]
    except (OSError, ValueError) as exc:
        return {}, {}, f"docs/ownership_policy.json invalid: {exc}"
    try:
        ret_data = json.loads(repo_graph.RETENTION_PATH.read_text(encoding="utf-8"))
        if not isinstance(ret_data, dict):
            return {}, {}, "docs/language_retention.json is not a JSON object"
        retention_files = ret_data.get("files", {})
    except (OSError, ValueError) as exc:
        return {}, {}, f"docs/language_retention.json invalid: {exc}"
    try:
        routes_data = json.loads(repo_graph.ROUTES_PATH.read_text(encoding="utf-8"))
        if not isinstance(routes_data, dict):
            routes_error = "docs/task_routes.json is not a JSON object"
    except (OSError, ValueError) as exc:
        routes_error = f"docs/task_routes.json invalid: {exc}"
    info = {
        "rules": rules,
        "retention": retention_files,
        "routes_error": routes_error,
        "ownership_changed": any(
            p.endswith(("ownership_policy.json", "language_retention.json"))
            for p in canonical_changed
        ),
        "routes_changed": any(p.endswith("task_routes.json") for p in canonical_changed),
        "imports_changed": any(p.endswith("validate_imports.py") for p in canonical_changed),
    }
    return info, retention_files, None


def _live_file_parse(
    relpath: str,
    modules: list[str],
    mod_info: dict[str, dict],
    rules: list[dict],
    retention_files: dict,
) -> tuple[dict | None, list[dict], dict, dict[str, str], list[str], str | None]:
    """Parse one source file directly from disk; fail closed with explicit error."""
    path = ROOT / relpath
    if not path.is_file():
        return None, [], {}, {}, [], f"file missing or deleted: {relpath}"
    mid = repo_graph.owning_module(relpath, modules)
    if mid is None:
        return None, [], {}, {}, [], f"file outside known modules: {relpath}"
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        return None, [], {}, {}, [], f"cannot read {relpath}: {exc}"

    info = mod_info.get(mid)
    if info is None:
        rule_id, domain, lang = repo_graph.classify(relpath, rules)
        synthetic = repo_graph.synthetic_for(mid)
        info = {
            "owner": rule_id or (mid if synthetic else "UNKNOWN"),
            "domain": domain or (synthetic["domain"] if synthetic else "UNKNOWN"),
            "language": lang or (synthetic["required_language"] if synthetic else "PYTHON"),
            "owner_source": "policy" if rule_id else ("synthetic" if synthetic else "unknown"),
        }
    is_test = repo_graph.is_test_file(relpath)
    record: dict = {"path": relpath, "module": mid, "is_test": is_test}
    if is_test:
        record.update(
            {
                "owner": info["owner"],
                "domain": info["domain"],
                "language": info["language"],
                "owner_source": info["owner_source"],
                "retention_state": None,
            }
        )
    else:
        rule_id, domain, lang = repo_graph.classify(relpath, rules)
        if rule_id is not None:
            record.update(
                {
                    "owner": rule_id,
                    "domain": domain,
                    "language": lang or "UNKNOWN",
                    "owner_source": "policy",
                }
            )
        else:
            record.update(
                {
                    "owner": info["owner"],
                    "domain": info["domain"],
                    "language": info["language"],
                    "owner_source": info["owner_source"],
                }
            )
        record["retention_state"] = retention_files.get(relpath, {}).get("state")

    alias_data: dict = {"aliases": {}, "raw": {}}
    local: dict[str, str] = {}
    if relpath.endswith(".py"):
        try:
            ast.parse(text)
        except SyntaxError as exc:
            return None, [], alias_data, local, [], f"SyntaxError in {relpath}:{exc.lineno}"
        notes: list[dict] = []
        found, local, alias_data = repo_graph.parse_python_symbols(relpath, text, notes)
    elif relpath.endswith(".rs"):
        found = repo_graph.parse_rust_symbols(relpath, text.splitlines())
    else:
        found = repo_graph.parse_slint_symbols(relpath, text.splitlines())

    symbols: list[dict] = []
    for sym in found:
        sym["module"] = record["module"]
        sym["language"] = record["language"]
        sym["calls"] = []
        sym["called_by"] = []
        sym["callers_complete"] = relpath.endswith(".py")
        sym["tests"] = []
        symbols.append(sym)
    imports = _file_imports(relpath, text, modules)
    return record, symbols, alias_data, local, imports, None


def _unresolved_parse_errors(graph: dict) -> dict[str, str]:
    return {
        str(u.get("ref", "")): str(u.get("reason", "parse-failed"))
        for u in graph.get("unresolved", [])
        if u.get("kind") == "parse-failed"
    }


def _symbol_match_list(symbols: list[dict], name: str) -> list[dict]:
    if ":" in name or "::" in name:
        return [s for s in symbols if s["qualified"] == name]
    return [s for s in symbols if s["name"] == name]


def _resolve_dirty_file(
    name: str,
    graph: dict,
    delta: dict,
    canon: dict,
    mod_info: dict[str, dict],
    retention: dict,
    parse_errors: dict[str, str],
) -> dict:
    relpath = name.replace("\\", "/").lstrip("./")
    if not (ROOT / relpath).is_file():
        return _unknown_result(
            "file", name, f"file missing, renamed, or deleted on disk: {relpath}"
        )
    if relpath in parse_errors:
        return _unknown_result("file", name, f"file failed to parse: {parse_errors[relpath]}")
    unchanged = (
        relpath not in delta["changed_set"]
        and not canon["ownership_changed"]
        and (ROOT / relpath).is_file()
    )
    if unchanged:
        rec = repo_graph.query_file(graph, relpath)
        if rec is not None:
            return _resolved_result("file", name, rec, "index", "file and ownership inputs match")
    rec, _syms, _alias, _local, _imp, err = _live_file_parse(
        relpath, delta["all_modules"], mod_info, canon["rules"], retention
    )
    if err is not None or rec is None:
        return _unknown_result("file", name, err or f"cannot resolve file: {relpath}")
    return _resolved_result("file", name, rec, "live", "resolved modified/new file from source")


def _resolve_dirty_symbol(
    name: str,
    payload: dict,
    filemeta: dict[str, dict],
    delta: dict,
    canon: dict,
    mod_info: dict[str, dict],
    retention: dict,
    parse_errors: dict[str, str],
) -> dict:
    graph = payload["graph"]
    short = name.rsplit(":", 1)[-1].rsplit("::", 1)[-1]
    cached_hits = query_with_maps(payload, "symbol", name)
    assert isinstance(cached_hits, list)
    cached_files = {s["file"] for s in cached_hits}
    cached_modules = {s["module"] for s in cached_hits}
    caller_files: set[str] = set()
    by_qual = payload["maps"]["by_qual"]
    for sym in cached_hits:
        for cq in sym.get("called_by", []):
            cs = by_qual.get(cq)
            if cs is not None:
                caller_files.add(cs["file"])
    importer_files = {
        rp
        for rp, meta in filemeta.items()
        if cached_modules & set(meta.get("imports", []))
        or ({s["dotted"] for s in cached_hits} & set(meta.get("alias_targets", [])))
    }
    test_files = {t for sym in cached_hits for t in sym.get("tests", [])}
    affecting_existing = cached_files | caller_files | importer_files | test_files

    dirty_src = sorted(
        p
        for p in (delta["modified"] | delta["added"])
        if p.endswith(tuple(repo_graph.INDEX_EXTENSIONS))
    )
    # Also check parse-failed files from a partial refresh that mention or belong to affected scope.
    broken_in_graph = sorted(set(parse_errors) - delta["deleted"])

    def _touches_scope(relpath: str) -> bool:
        if relpath in affecting_existing:
            return True
        if filemeta.get(relpath, {}).get("module") in cached_modules:
            return True
        try:
            text = (ROOT / relpath).read_text(encoding="utf-8", errors="ignore")
        except OSError:
            return True
        return short in text

    for broken_rel in broken_in_graph:
        if _touches_scope(broken_rel):
            return _unknown_result(
                "symbol",
                name,
                f"cannot verify symbol {name!r}: broken WIP in "
                f"{broken_rel} ({parse_errors[broken_rel]})",
            )

    relevant_dirty = [d for d in dirty_src if _touches_scope(d)]
    # Fast path: file and every affecting dependency/importer are clean on disk.
    if (
        cached_hits
        and not (affecting_existing & delta["changed_set"])
        and not relevant_dirty
        and not canon["ownership_changed"]
    ):
        return _resolved_result(
            "symbol", name, cached_hits, "index", "file and dependencies verified unchanged"
        )

    # Parse every dirty file touching this symbol's scope from live source.
    live_by_file: dict[str, dict] = {}
    for relpath in relevant_dirty:
        rec, syms, alias_data, local, imports, err = _live_file_parse(
            relpath, delta["all_modules"], mod_info, canon["rules"], retention
        )
        if err is not None:
            return _unknown_result("symbol", name, f"cannot verify symbol {name!r}: {err}")
        live_by_file[relpath] = {
            "record": rec,
            "symbols": syms,
            "alias": alias_data,
            "local": local,
            "imports": imports,
        }

    # Combine survivors from unaffected files with live symbols from dirty/new files.
    results: list[dict] = [
        dict(sym)
        for sym in cached_hits
        if sym["file"] not in delta["deleted"] and sym["file"] not in delta["modified"]
    ]
    for _relpath, parsed in live_by_file.items():
        results.extend(_symbol_match_list(parsed["symbols"], name))

    if not results:
        if cached_files & delta["deleted"]:
            gone = sorted(cached_files & delta["deleted"])
            return _unknown_result(
                "symbol", name, f"defining file deleted or renamed: {', '.join(gone)}"
            )
        if cached_files & delta["modified"]:
            edited = sorted(cached_files & delta["modified"])
            return _unknown_result(
                "symbol",
                name,
                f"symbol {name!r} removed or renamed in modified file: {', '.join(edited)}",
            )
        return _unknown_result("symbol", name, f"symbol {name!r} not found in index or live source")

    # Recompute live caller/call edges across changed files so import edits never stay stale.
    target_quals = {s["qualified"]: s for s in results}
    live_dotted = {
        sym["dotted"]: sym["qualified"]
        for parsed in live_by_file.values()
        for sym in parsed["symbols"]
    }
    combined_dotted = {s["dotted"]: s["qualified"] for s in graph.get("symbols", [])}
    for s in results:
        combined_dotted[s["dotted"]] = s["qualified"]
    combined_dotted.update(live_dotted)

    for sym in results:
        relpath = sym["file"]
        sym_calls = list(sym.get("calls", []))
        if relpath in live_by_file and relpath.endswith(".py"):
            call_map = repo_graph.resolve_file_calls(
                combined_dotted, live_by_file[relpath]["alias"], live_by_file[relpath]["local"]
            )
            sym_calls = call_map.get(sym["qualified"], [])
        sym["calls"] = sym_calls
        if sym_calls and sym["qualified"] in target_quals:
            target_quals[sym["qualified"]]["calls"] = sym_calls

    if caller_files & delta["changed_set"] or any(
        d in live_by_file and d.endswith(".py") for d in relevant_dirty
    ):
        updated_callers_map: dict[str, set[str]] = {}
        for sym in results:
            q = sym["qualified"]
            kept = {
                cq
                for cq in sym.get("called_by", [])
                if (cs := by_qual.get(cq)) is not None
                and cs["file"] not in delta["deleted"]
                and cs["file"] not in live_by_file
            }
            updated_callers_map[q] = kept
        for d, parsed in live_by_file.items():
            if not d.endswith(".py"):
                continue
            call_map = repo_graph.resolve_file_calls(
                combined_dotted, parsed["alias"], parsed["local"]
            )
            for caller_q, targets in call_map.items():
                for target_q in targets:
                    if target_q in updated_callers_map:
                        updated_callers_map[target_q].add(caller_q)
        for sym in results:
            sym["called_by"] = sorted(updated_callers_map.get(sym["qualified"], set()))
            sym["tests"] = [t for t in sym.get("tests", []) if t not in delta["deleted"]]

    results.sort(key=lambda s: s["qualified"])
    source = "live" if any(s["file"] in live_by_file for s in results) else "index"
    if source == "index" and (affecting_existing & delta["changed_set"]):
        source = "mixed"
    return _resolved_result("symbol", name, results, source, "resolved with live dependency checks")


def _resolve_dirty_deps(
    kind: str,
    name: str,
    payload: dict,
    filemeta: dict[str, dict],
    delta: dict,
    canon: dict,
    mod_info: dict[str, dict],
    retention: dict,
    parse_errors: dict[str, str],
) -> dict:
    if canon.get("routes_error"):
        return _unknown_result(kind, name, str(canon["routes_error"]))
    if canon["imports_changed"]:
        return _unknown_result(
            kind, name, "validate_imports.py changed during dirty state; full rebuild required"
        )
    graph = payload["graph"]
    module = repo_graph.query_module(graph, name)
    if module is None:
        return _unknown_result(kind, name, f"module not in index: {name}")

    dirty_src = sorted(
        p
        for p in (delta["modified"] | delta["added"])
        if p.endswith(tuple(repo_graph.INDEX_EXTENSIONS))
    )
    if kind == "deps":
        scope_dirty = [
            p for p in dirty_src if repo_graph.owning_module(p, delta["all_modules"]) == name
        ]
        scope_broken = [
            p for p in parse_errors if repo_graph.owning_module(p, delta["all_modules"]) == name
        ]
        if scope_broken:
            return _unknown_result(
                kind, name, f"cannot verify deps for {name}: parse failed in {scope_broken[0]}"
            )
        if (
            not scope_dirty
            and not [p for p in delta["deleted"] if p.startswith(name + "/")]
            and not canon["routes_changed"]
        ):
            cached = query_with_maps(payload, "deps", name)
            assert isinstance(cached, dict)
            return _resolved_result(kind, name, cached, "index", "module sources unchanged")

        actual: set[str] = set()
        for rp, meta in filemeta.items():
            if (
                meta.get("module") == name
                and not meta.get("is_test")
                and rp not in delta["changed_set"]
            ):
                actual.update(t for t in meta.get("imports", []) if t != name)
        for rp in scope_dirty:
            rec, _s, _a, _l, imports, err = _live_file_parse(
                rp, delta["all_modules"], mod_info, canon["rules"], retention
            )
            if err is not None or rec is None:
                return _unknown_result(kind, name, f"cannot verify deps for {name}: {err}")
            if not rec["is_test"]:
                actual.update(t for t in imports if t != name)
        declared = list(module["depends_on_declared"])
        if canon["routes_changed"]:
            routes_doc = json.loads(repo_graph.ROUTES_PATH.read_text(encoding="utf-8"))
            declared = sorted(
                {
                    dep
                    for r in routes_doc.get("routes", [])
                    if isinstance(r, dict) and r.get("owner_module") == name
                    for dep in r.get("depends_on", [])
                    if dep != name
                }
            )
        return _resolved_result(
            kind, name, {"module": name, "declared": declared, "actual": sorted(actual)}, "live"
        )

    # kind == "dependents"
    for p in parse_errors:
        if filemeta.get(p, {}).get("module") != name:
            return _unknown_result(
                kind, name, f"cannot verify dependents for {name}: broken WIP in {p}"
            )
    if not dirty_src and not delta["deleted"]:
        cached = query_with_maps(payload, "dependents", name)
        assert isinstance(cached, dict)
        return _resolved_result(kind, name, cached, "index", "dependents verified unchanged")
    dependents_set: set[str] = set()
    for rp, meta in filemeta.items():
        if meta.get("is_test") or rp in delta["changed_set"]:
            continue
        if name in meta.get("imports", []) and meta.get("module") != name:
            dependents_set.add(meta["module"])
    for rp in dirty_src:
        rec, _s, _a, _l, imports, err = _live_file_parse(
            rp, delta["all_modules"], mod_info, canon["rules"], retention
        )
        if err is not None or rec is None:
            return _unknown_result(kind, name, f"cannot verify dependents for {name}: {err}")
        if not rec["is_test"] and name in imports and rec["module"] != name:
            dependents_set.add(rec["module"])
    return _resolved_result(
        kind, name, {"module": name, "depended_on_by": sorted(dependents_set)}, "live"
    )


def _resolve_from_dirty_worktree(kind: str, name: str, rebuild_error: str) -> dict:
    """Resolve a query safely when full rebuild fails or tree is mid-edit (fail closed)."""
    last_good = _load_last_good()
    if last_good is None:
        return _unknown_result(
            kind, name, f"no valid last-good index available after rebuild failure: {rebuild_error}"
        )
    _state, manifest, filemeta, payload = last_good
    graph = payload["graph"]
    mod_info = {m["id"]: m for m in graph.get("modules", [])}
    delta = _collect_dirty_delta(manifest, list(mod_info))
    canon, retention, canon_err = _load_live_canonical(delta["canonical_changed"])
    if canon_err is not None:
        return _unknown_result(kind, name, f"cannot verify query: {canon_err}")
    parse_errors = _unresolved_parse_errors(graph)

    if kind == "file":
        return _resolve_dirty_file(name, graph, delta, canon, mod_info, retention, parse_errors)
    if kind == "symbol":
        return _resolve_dirty_symbol(
            name, payload, filemeta, delta, canon, mod_info, retention, parse_errors
        )
    if kind in ("deps", "dependents"):
        return _resolve_dirty_deps(
            kind, name, payload, filemeta, delta, canon, mod_info, retention, parse_errors
        )

    # module / tests / owner / contract: require affecting scope to be free of broken/stale edits
    affected_broken = [
        p
        for p in sorted((delta["changed_set"] - delta["deleted"]) | set(parse_errors))
        if p.endswith(tuple(repo_graph.INDEX_EXTENSIONS))
        and (
            kind in ("owner", "contract")
            or repo_graph.owning_module(p, delta["all_modules"]) == name
        )
    ]
    if canon["ownership_changed"] or (kind in ("contract", "tests") and canon["routes_changed"]):
        return _unknown_result(
            kind,
            name,
            f"cannot verify {kind} for {name!r}: canonical inputs changed ({rebuild_error})",
        )
    if (delta["deleted"] or affected_broken) and any(
        p in parse_errors or p in delta["modified"] or p in delta["added"] for p in affected_broken
    ):
        return _unknown_result(
            kind,
            name,
            f"cannot verify {kind} for {name!r}: uncommitted WIP in {affected_broken[0]}",
        )
    if kind == "module" and not (ROOT / name).is_dir():
        return _unknown_result(kind, name, f"module directory missing on disk: {name}")
    res = query_with_maps(payload, kind, name)
    if res is None or res == []:
        return _unknown_result(kind, name, f"{kind} {name!r} not found in index")
    return _resolved_result(kind, name, res, "index", "target scope verified unchanged")


def resolve_query(kind: str, name: str, *, allow_refresh: bool = True) -> dict:
    """Resolve an index query safely even in a dirty worktree (never serve stale RESOLVED).

    Uses fresh index when clean, falls back to per-file dependency verification
    + live source parsing when rebuild fails or tree has unrelated broken WIP,
    and returns ``{"status": "UNKNOWN", "reason": ...}`` if verification fails.
    """
    if kind not in repo_graph.QUERIES:
        return _unknown_result(kind, name, f"unknown query kind: {kind}")
    if not name:
        return _unknown_result(kind, name, "query name must be non-empty")

    if not allow_refresh:
        return _resolve_from_dirty_worktree(kind, name, "refresh skipped (dirty probe)")

    try:
        payload = ensure_fresh()
    except (IndexError, IndexLockedError, repo_graph.GraphError, OSError, ValueError) as exc:
        return _resolve_from_dirty_worktree(kind, name, str(exc))

    parse_errors = _unresolved_parse_errors(payload["graph"])
    if parse_errors:
        last_good = _load_last_good()
        if last_good is not None:
            _state, manifest, filemeta, _ = last_good
            mod_info = {m["id"]: m for m in payload["graph"].get("modules", [])}
            delta = _collect_dirty_delta(manifest, list(mod_info))
            canon, retention, canon_err = _load_live_canonical(delta["canonical_changed"])
            if canon_err is not None:
                return _unknown_result(kind, name, canon_err)
            if kind == "file":
                return _resolve_dirty_file(
                    name, payload["graph"], delta, canon, mod_info, retention, parse_errors
                )
            if kind == "symbol":
                return _resolve_dirty_symbol(
                    name, payload, filemeta, delta, canon, mod_info, retention, parse_errors
                )
            if kind in ("deps", "dependents"):
                return _resolve_dirty_deps(
                    kind, name, payload, filemeta, delta, canon, mod_info, retention, parse_errors
                )
            for broken_rel, reason in parse_errors.items():
                if repo_graph.owning_module(broken_rel, delta["all_modules"]) == name:
                    return _unknown_result(
                        kind, name, f"cannot verify {kind} {name!r}: {broken_rel} ({reason})"
                    )

    result = query_with_maps(payload, kind, name)
    if result is None or result == []:
        return _unknown_result(kind, name, f"{kind} {name!r} not found in index")
    return _resolved_result(kind, name, result, "index", "fresh index verified")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Always-warm repository index")
    parser.add_argument(
        "--refresh", action="store_true", help="incremental refresh (or full when unsafe)"
    )
    parser.add_argument("--full", action="store_true", help="force full rebuild with --refresh")
    parser.add_argument("--status", action="store_true", help="read-only freshness probe")
    parser.add_argument("--check", action="store_true", help="self-validation (read-only)")
    parser.add_argument("--stats", action="store_true", help="phase-1 vs phase-2 benchmark")
    parser.add_argument("--query", choices=repo_graph.QUERIES, help="lookup kind (freshness first)")
    parser.add_argument("--name", default="", help="module/file/symbol/owner name")
    args = parser.parse_args(argv)
    if args.status:
        print(json.dumps(freshness(), indent=2, sort_keys=True))
        return 0
    if args.check:
        errors = self_check()
        if errors:
            print(f"REPO_INDEX FAIL: {len(errors)} problem(s)")
            for error in errors:
                print(f"  - {error}")
            return 1
        print("REPO_INDEX PASS: warm payload agrees with graph and canonical state")
        return 0
    if args.stats:
        try:
            print(json.dumps(benchmark(), indent=2, sort_keys=True))
        except (OSError, ValueError, IndexError, repo_graph.GraphError) as exc:
            print(f"REPO_INDEX FAIL: {exc}")
            return 1
        return 0
    if args.refresh:
        try:
            result = refresh(full=args.full)
        except (IndexError, IndexLockedError, repo_graph.GraphError) as exc:
            print(f"REPO_INDEX FAIL: {exc}")
            return 1
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0
    if args.query:
        if not args.name:
            print("REPO_INDEX FAIL: --name is required with --query", file=sys.stderr)
            return 1
        resolved = resolve_query(args.query, args.name)
        if resolved["status"] != "RESOLVED":
            print(
                json.dumps(
                    {
                        "status": "UNKNOWN",
                        "query": args.query,
                        "name": args.name,
                        "reason": resolved["reason"],
                    },
                    indent=2,
                    sort_keys=True,
                )
            )
            return 2
        print(json.dumps(resolved["result"], indent=2, sort_keys=True))
        return 0
    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
