"""Persistence for strategies — Python-native."""

from __future__ import annotations

import json
import os
import uuid
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

DEFAULT_NAME = "Untitled Strategy"
DEFAULT_CODE = """from strategy.strategies.base import PythonStrategy

class Strategy(PythonStrategy):
    def on_bar_logic(self, view):
        # Example: buy when close > open
        if view.bar.close > view.bar.open:
            self.buy()
"""

# Python-native built-in strategies
LEGACY_OBR_NAME = "OBR SELL v1.0"


def _library_root() -> Path:
    """The strategy library root, resolved once per call.

    Precedence: ``VAYREN_STRATEGIES`` env var → ``<data_dir>/strategies`` when a
    usable ``data_dir`` is supplied → a per-user default under the home
    directory. There is deliberately **no** machine-specific absolute path
    here: the previous ``D:\\VAYREN_STRATEGIES`` literal broke on any machine
    without a ``D:`` drive and contradicted the documented "every path is
    derived from ``data_dir`` and overridable" contract.
    """
    override = os.environ.get("VAYREN_STRATEGIES")
    if override:
        return Path(override)
    return Path.home() / ".vayren" / "strategies"


def strategy_dir(data_dir: Path | str | None = None) -> Path:
    """Resolve the strategy library folder.

    ``VAYREN_STRATEGIES`` (env) always wins. Otherwise, when ``data_dir``
    itself already holds ``*.py`` files it IS the library (pre-v1.11
    workstation layout, e.g. ``D:\\VAYREN_STRATEGIES`` with ``OBR.py`` at
    the top level) and is used as-is. Else the library is
    ``<data_dir>/strategies`` — colocated with the candle store so a single
    data root is self-contained — except under a test/temp data dir, where
    the same rule applies but is created eagerly. When no ``data_dir`` is
    given, a per-user default is used.
    """
    env_root = os.environ.get("VAYREN_STRATEGIES")
    if env_root:
        d = Path(env_root)
        if not d.is_dir():
            d.mkdir(parents=True, exist_ok=True)
        return d

    if data_dir is not None:
        p = Path(data_dir)
        # Legacy layout: strategies live directly in the given folder.
        with suppress(Exception):
            if any(p.glob("*.py")):
                return p
        # Colocate the library with the data root; never escape to a global path.
        d = p / "strategies"
        if not d.is_dir():
            with suppress(Exception):
                d.mkdir(parents=True, exist_ok=True)
        return d

    d = _library_root()
    if not d.is_dir():
        with suppress(Exception):
            d.mkdir(parents=True, exist_ok=True)
    return d


def strategy_path(name: str, data_dir: Path | str | None = None) -> Path:
    safe = "".join(c if c.isalnum() or c in " -_." else "_" for c in name).strip()
    if not safe:
        safe = "strategy"
    return strategy_dir(data_dir) / f"{safe}.py"


@dataclass(frozen=True)
class StrategyRecord:
    id: str
    name: str
    code: str
    created_at: str
    updated_at: str
    version: str = "1.0"
    status: str = "ACTIVE"
    versions: tuple[dict[str, Any], ...] = ()


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _read_record(path: Path) -> StrategyRecord | None:
    try:
        text = path.read_text(encoding="utf-8")
    except Exception:
        return None
    try:
        data = json.loads(text)
        if isinstance(data, dict) and "id" in data and "code" in data:
            raw_versions = data.get("versions", [])
            versions_tuple = tuple(raw_versions) if isinstance(raw_versions, list) else ()
            return StrategyRecord(
                id=str(data["id"]),
                name=str(data.get("name", path.stem)),
                code=str(data["code"]),
                created_at=str(data.get("created_at", "")),
                updated_at=str(data.get("updated_at", "")),
                version=str(data.get("version", "1.0")),
                status=str(data.get("status", "ACTIVE")),
                versions=versions_tuple,
            )
    except Exception:
        pass
    # Fallback: plain Python file
    return StrategyRecord(id=path.stem, name=path.stem, code=text, created_at="", updated_at="")


def _write_record(path: Path, record: StrategyRecord) -> Path:
    payload = {
        "id": record.id,
        "name": record.name,
        "code": record.code,
        "created_at": record.created_at,
        "updated_at": record.updated_at,
        "version": record.version,
        "status": record.status,
        "versions": list(record.versions),
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def save_strategy(code: str, name: str = DEFAULT_NAME, data_dir: Path | str | None = None) -> Path:
    p = strategy_path(name, data_dir)
    now = _now_iso()
    existing = _read_record(p) if p.exists() else None
    if existing is not None:
        record = StrategyRecord(
            id=existing.id,
            name=name,
            code=code,
            created_at=existing.created_at or now,
            updated_at=now,
            version=existing.version,
        )
    else:
        record = StrategyRecord(
            id=str(uuid.uuid4()), name=name, code=code, created_at=now, updated_at=now
        )
    return _write_record(p, record)


def load_strategy(name: str = DEFAULT_NAME, data_dir: Path | str | None = None) -> str | None:
    p = strategy_path(name, data_dir)
    if not p.exists():
        return None
    record = _read_record(p)
    return record.code if record else None


def load_strategy_record(name: str, data_dir: Path | str | None = None) -> StrategyRecord | None:
    p = strategy_path(name, data_dir)
    if not p.exists():
        return None
    return _read_record(p)


def list_strategies(data_dir: Path | str | None = None) -> list[str]:
    d = strategy_dir(data_dir)
    names: list[str] = []
    for p in d.glob("*.py"):
        try:
            names.append(p.stem)
        except Exception:
            continue
    return sorted(names)


def list_strategies_with_mtime(data_dir: Path | str | None = None) -> list[tuple[str, float]]:
    d = strategy_dir(data_dir)
    items: list[tuple[str, float]] = []
    for p in d.glob("*.py"):
        try:
            items.append((p.stem, p.stat().st_mtime))
        except Exception:
            continue
    return sorted(items)


def delete_strategy(name: str, data_dir: Path | str | None = None) -> bool:
    p = strategy_path(name, data_dir)
    if not p.exists():
        return False
    p.unlink()
    return True


def rename_strategy(old_name: str, new_name: str, data_dir: Path | str | None = None) -> Path:
    src = strategy_path(old_name, data_dir)
    if not src.exists():
        raise FileNotFoundError(f"strategy not found: {old_name}")
    dst = strategy_path(new_name, data_dir)
    if dst.exists():
        raise FileExistsError(f"strategy already exists: {new_name}")
    record = _read_record(src)
    if record is not None:
        updated = StrategyRecord(
            id=record.id,
            name=new_name,
            code=record.code,
            created_at=record.created_at or _now_iso(),
            updated_at=_now_iso(),
            version=record.version,
        )
        _write_record(dst, updated)
        src.unlink()
        return dst
    return src.rename(dst)


def duplicate_strategy(name: str, copy_name: str, data_dir: Path | str | None = None) -> Path:
    record = load_strategy_record(name, data_dir)
    if record is None:
        raise FileNotFoundError(f"strategy not found: {name}")
    return save_strategy(record.code, copy_name, data_dir)


def list_strategy_records(data_dir: Path | str | None = None) -> list[StrategyRecord]:
    d = strategy_dir(data_dir)
    records: list[StrategyRecord] = []
    for p in d.glob("*.py"):
        rec = _read_record(p)
        if rec is not None:
            records.append(rec)
    return sorted(records, key=lambda r: r.name.lower())


def get_strategy_by_id(
    strategy_id: str, data_dir: Path | str | None = None
) -> StrategyRecord | None:
    for rec in list_strategy_records(data_dir):
        if rec.id == strategy_id:
            return rec
    return None


def update_strategy(
    strategy_id: str,
    new_code: str | None = None,
    new_name: str | None = None,
    new_status: str | None = None,
    bump_version: bool = False,
    data_dir: Path | str | None = None,
) -> StrategyRecord | None:
    for rec in list_strategy_records(data_dir):
        if rec.id == strategy_id:
            code = new_code if new_code is not None else rec.code
            name = new_name if new_name is not None else rec.name
            status = new_status if new_status is not None else rec.status
            now = _now_iso()

            # Version history snapshot
            versions = list(rec.versions)
            version = rec.version
            if bump_version or (new_code is not None and new_code != rec.code):
                versions.append(
                    {
                        "version": rec.version,
                        "code": rec.code,
                        "saved_at": now,
                    }
                )
                # Bump minor version if code changed or explicitly requested
                try:
                    parts = rec.version.split(".")
                    major = int(parts[0])
                    minor = int(parts[1]) if len(parts) > 1 else 0
                    version = f"{major}.{minor + 1}"
                except Exception:
                    version = f"{rec.version}.1"

            if name != rec.name:
                old_path = strategy_path(rec.name, data_dir)
                new_path = strategy_path(name, data_dir)
                if new_path.exists() and new_path != old_path:
                    raise FileExistsError(f"strategy already exists: {name}")
                updated = StrategyRecord(
                    id=rec.id,
                    name=name,
                    code=code,
                    created_at=rec.created_at,
                    updated_at=now,
                    version=version,
                    status=status,
                    versions=tuple(versions),
                )
                _write_record(new_path, updated)
                if old_path != new_path:
                    old_path.unlink(missing_ok=True)
                return updated

            updated = StrategyRecord(
                id=rec.id,
                name=name,
                code=code,
                created_at=rec.created_at,
                updated_at=now,
                version=version,
                status=status,
                versions=tuple(versions),
            )
            _write_record(strategy_path(name, data_dir), updated)
            return updated
    return None


def archive_strategy(name_or_id: str, data_dir: Path | str | None = None) -> bool:
    """Set strategy lifecycle status to ARCHIVED."""
    for rec in list_strategy_records(data_dir):
        if rec.id == name_or_id or rec.name.lower() == name_or_id.lower():
            update_strategy(rec.id, new_status="ARCHIVED", data_dir=data_dir)
            return True
    return False


def rollback_strategy(
    name_or_id: str, target_version: str, data_dir: Path | str | None = None
) -> StrategyRecord | None:
    """Roll back strategy code to a previous version from its history."""
    for rec in list_strategy_records(data_dir):
        if rec.id == name_or_id or rec.name.lower() == name_or_id.lower():
            for v_entry in reversed(rec.versions):
                if v_entry.get("version") == target_version:
                    target_code = v_entry.get("code", "")
                    return update_strategy(
                        rec.id, new_code=target_code, bump_version=True, data_dir=data_dir
                    )
    return None


def create_strategy(
    name: str,
    code: str,
    version: str = "1.0",
    status: str = "ACTIVE",
    data_dir: Path | str | None = None,
) -> StrategyRecord:
    p = strategy_path(name, data_dir)
    if p.exists():
        raise FileExistsError(f"strategy already exists: {name}")
    now = _now_iso()
    record = StrategyRecord(
        id=str(uuid.uuid4()),
        name=name,
        code=code,
        created_at=now,
        updated_at=now,
        version=version,
        status=status,
        versions=(),
    )
    _write_record(p, record)
    return record
