"""L2 persistent derived backtest cache (pure JSON + SHA-256, crash-safe).

Stores only derived chart/backtest results under an isolated cache directory.
Never modifies original CandleDB files, never uses pickle/executable
serialization, never stores credentials, and auto-recovers from corruption.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

BACKTEST_CACHE_SCHEMA_VERSION = 1
DEFAULT_MAX_ENTRIES = 256
DEFAULT_MAX_BYTES = 64 * 1024 * 1024  # 64 MB


def default_backtest_cache_dir() -> Path:
    """Default isolated directory for derived persistent backtest caches."""
    override = (os.environ.get("VAYREN_BACKTEST_CACHE_DIR") or "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".vayren" / "backtest_cache"


@dataclass(frozen=True, slots=True)
class BacktestCacheKey:
    """Complete content-addressed identity for one derived backtest entry."""

    exchange: str
    symbol: str
    timeframe: str
    strategy_id: str
    strategy_version: str
    strategy_impl_hash: str
    params_hash: str
    bar_range_key: str
    data_digest: str
    agg_rules_version: str = "v1"
    calendar_version: str = "nse-ist-v1"
    schema_version: int = BACKTEST_CACHE_SCHEMA_VERSION
    chart_range_key: str = ""

    def canonical_dict(self) -> dict[str, Any]:
        return {
            "exchange": self.exchange.upper(),
            "symbol": self.symbol.upper(),
            "timeframe": self.timeframe.lower(),
            "strategy_id": self.strategy_id,
            "strategy_version": self.strategy_version,
            "strategy_impl_hash": self.strategy_impl_hash,
            "params_hash": self.params_hash,
            "bar_range_key": self.bar_range_key,
            "data_digest": self.data_digest,
            "agg_rules_version": self.agg_rules_version,
            "calendar_version": self.calendar_version,
            "schema_version": self.schema_version,
            "chart_range_key": self.chart_range_key,
        }

    def digest(self) -> str:
        raw = json.dumps(self.canonical_dict(), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def _payload_sha256(payload: dict[str, Any]) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


class PersistentBacktestCache:
    """Bounded, atomic, checksum-verified JSON cache for derived backtest outputs."""

    def __init__(
        self,
        cache_dir: str | Path | None = None,
        *,
        max_entries: int = DEFAULT_MAX_ENTRIES,
        max_bytes: int = DEFAULT_MAX_BYTES,
        enabled: bool | None = None,
    ) -> None:
        self._dir = Path(cache_dir) if cache_dir is not None else default_backtest_cache_dir()
        self._max_entries = max(1, int(max_entries))
        self._max_bytes = max(1024, int(max_bytes))
        self._enabled = (
            bool(enabled) if enabled is not None else not os.environ.get("VAYREN_DISABLE_BT_CACHE")
        )
        self._lock = threading.RLock()
        self.hits = 0
        self.misses = 0
        self.corrupt_evictions = 0
        self.writes = 0
        self.write_failures = 0

    @property
    def cache_dir(self) -> Path:
        return self._dir

    @property
    def enabled(self) -> bool:
        return self._enabled

    def _entry_path(self, key: BacktestCacheKey) -> Path:
        return self._dir / f"{key.digest()}.json"

    def get(self, key: BacktestCacheKey) -> dict[str, Any] | None:
        """Load and verify one cached entry; auto-remove corrupt/incompatible files."""
        if not self._enabled:
            return None
        path = self._entry_path(key)
        with self._lock:
            if not path.is_file():
                self.misses += 1
                return None
            try:
                raw = path.read_text(encoding="utf-8")
                envelope = json.loads(raw)
            except (OSError, ValueError):
                self._remove_quietly(path)
                self.corrupt_evictions += 1
                self.misses += 1
                return None
            if not isinstance(envelope, dict):
                self._remove_quietly(path)
                self.corrupt_evictions += 1
                self.misses += 1
                return None
            if envelope.get("schema_version") != BACKTEST_CACHE_SCHEMA_VERSION:
                self._remove_quietly(path)
                self.corrupt_evictions += 1
                self.misses += 1
                return None
            if envelope.get("key") != key.canonical_dict():
                self._remove_quietly(path)
                self.corrupt_evictions += 1
                self.misses += 1
                return None
            payload = envelope.get("payload")
            expected_sha = envelope.get("payload_sha256")
            if not isinstance(payload, dict) or not isinstance(expected_sha, str):
                self._remove_quietly(path)
                self.corrupt_evictions += 1
                self.misses += 1
                return None
            try:
                actual_sha = _payload_sha256(payload)
            except (TypeError, ValueError):
                self._remove_quietly(path)
                self.corrupt_evictions += 1
                self.misses += 1
                return None
            if actual_sha != expected_sha:
                self._remove_quietly(path)
                self.corrupt_evictions += 1
                self.misses += 1
                return None
            try:
                now = time.time()
                os.utime(path, (now, now))
            except OSError:
                pass
            self.hits += 1
            return payload

    def put(self, key: BacktestCacheKey, payload: dict[str, Any]) -> bool:
        """Atomically persist one verified JSON entry (temp + fsync + replace)."""
        if not self._enabled:
            return False
        try:
            sha = _payload_sha256(payload)
            envelope = {
                "schema_version": BACKTEST_CACHE_SCHEMA_VERSION,
                "created_at": time.time(),
                "key": key.canonical_dict(),
                "payload_sha256": sha,
                "payload": payload,
            }
            encoded = json.dumps(envelope, separators=(",", ":"), allow_nan=False)
        except (TypeError, ValueError):
            with self._lock:
                self.write_failures += 1
            return False
        if len(encoded.encode("utf-8")) > self._max_bytes:
            return False
        with self._lock:
            tmp: Path | None = None
            try:
                self._dir.mkdir(parents=True, exist_ok=True)
                path = self._entry_path(key)
                tmp = path.with_name(f".{path.stem}.{os.getpid()}.{threading.get_ident()}.tmp")
                with tmp.open("w", encoding="utf-8") as fh:
                    fh.write(encoded)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(tmp, path)
                self.writes += 1
                self._evict_if_needed()
                return True
            except OSError:
                self.write_failures += 1
                if tmp is not None:
                    self._remove_quietly(tmp)
                return False

    def clear(self) -> int:
        """Delete all derived cache entries (never touches CandleDB files)."""
        removed = 0
        with self._lock:
            if not self._dir.is_dir():
                return 0
            for path in self._dir.glob("*.json"):
                if self._remove_quietly(path):
                    removed += 1
            for tmp in self._dir.glob("*.tmp"):
                self._remove_quietly(tmp)
        return removed

    def stats(self) -> dict[str, int]:
        with self._lock:
            entries = 0
            total_bytes = 0
            if self._dir.is_dir():
                for path in self._dir.glob("*.json"):
                    try:
                        total_bytes += path.stat().st_size
                        entries += 1
                    except OSError:
                        continue
            return {
                "hits": self.hits,
                "misses": self.misses,
                "writes": self.writes,
                "write_failures": self.write_failures,
                "corrupt_evictions": self.corrupt_evictions,
                "entries": entries,
                "bytes": total_bytes,
            }

    def _evict_if_needed(self) -> None:
        items: list[tuple[float, int, Path]] = []
        total_bytes = 0
        for path in self._dir.glob("*.json"):
            try:
                st = path.stat()
            except OSError:
                continue
            items.append((st.st_mtime, st.st_size, path))
            total_bytes += st.st_size
        if len(items) <= self._max_entries and total_bytes <= self._max_bytes:
            return
        items.sort(key=lambda item: item[0])  # oldest first (LRU)
        remaining = len(items)
        for _mtime, size, path in items:
            if remaining <= self._max_entries and total_bytes <= self._max_bytes:
                break
            if self._remove_quietly(path):
                remaining -= 1
                total_bytes -= size

    @staticmethod
    def _remove_quietly(path: Path) -> bool:
        try:
            path.unlink()
            return True
        except OSError:
            return False
