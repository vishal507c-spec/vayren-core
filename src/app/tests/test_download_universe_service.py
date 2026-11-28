"""The download universe comes only from the authoritative NSE catalog."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from app.services.download_universe_service import DownloadUniverseService
from strategy.instrument_master import catalog_path


def _payload(symbols: list[str]) -> str:
    header = (
        "instrument_token,exchange_token,tradingsymbol,name,last_price,expiry,strike,"
        "tick_size,lot_size,instrument_type,segment,exchange\n"
    )
    rows = [f"{i},{i},{s},TEST {s},10,,0,0.05,1,EQ,NSE,NSE" for i, s in enumerate(symbols, start=1)]
    return header + "\n".join(rows) + "\n"


def test_catalog_is_authoritative_and_cached(tmp_path: Path) -> None:
    symbols = [f"EQ{i:04d}" for i in range(1000)]
    calls: list[int] = []

    def fetch() -> str:
        calls.append(1)
        return _payload(symbols)

    service = DownloadUniverseService(tmp_path, fetch=fetch, refresh_interval_s=60.0)
    snap = service.snapshot()
    assert snap.source == "kite-instruments-nse"
    assert snap.is_authoritative is True
    assert snap.stale is False
    assert service.symbols() == symbols
    assert catalog_path(tmp_path).is_file()
    assert len(calls) == 1

    # Repeated snapshots reuse the fresh cache: no provider call per UI tick.
    service.snapshot()
    assert len(calls) == 1


def test_failed_refresh_without_cache_fails_closed(tmp_path: Path) -> None:
    def fetch() -> str:
        raise RuntimeError("provider unavailable")

    service = DownloadUniverseService(tmp_path, fetch=fetch, refresh_interval_s=0.0)
    snap = service.snapshot()
    assert snap.symbols == ()
    assert "provider unavailable" in snap.error
    assert service.symbols() == []
    assert not catalog_path(tmp_path).exists()


def test_stale_cache_is_kept_with_honest_error(tmp_path: Path) -> None:
    symbols = [f"EQ{i:04d}" for i in range(1000)]
    good = DownloadUniverseService(
        tmp_path, fetch=lambda: _payload(symbols), refresh_interval_s=60.0
    )
    assert good.snapshot().symbols
    cache = catalog_path(tmp_path)
    data = json.loads(cache.read_text(encoding="utf-8"))
    data["fetched_at"] = "2000-01-01T00:00:00+00:00"
    cache.write_text(json.dumps(data), encoding="utf-8")

    def broken() -> str:
        raise RuntimeError("offline")

    service = DownloadUniverseService(tmp_path, fetch=broken, refresh_interval_s=0.0)
    snap = service.snapshot()
    assert snap.symbols  # last good catalog still selectable
    assert "offline" in snap.error
    assert snap.stale is True

    summary: dict[str, Any] = service.summary()
    assert summary["count"] == 1000
    assert summary["authoritative"] is True
