"""Tick-master composition: single source, conflict exclusion, fail-closed."""

from __future__ import annotations

from pathlib import Path

from app.services.tick_master_service import (
    apply_to_registry,
    refresh_tick_master,
    tick_master_path,
)
from broker.providers.fyers.symbol_master import MIN_PLAUSIBLE_ROWS
from strategy.instrument_master import TickSizeRegistry, catalog_path


def _row(symbol: str, tick: str = "0.05", day: str = "") -> str:
    day = day or __import__("datetime").datetime.now(__import__("datetime").UTC).date().isoformat()
    return (
        f"1,{symbol} LTD,0,1,{tick},INE000A01001,0915-1530:,{day},,"
        f"NSE:{symbol}-EQ,10,10,1,{symbol},1,-1.0,XX,1,None,1,2.9"
    )


def _payload(extra: list[str] | None = None, day: str = "") -> str:
    rows = [_row(f"SYM{i:05d}", "0.01", day=day) for i in range(MIN_PLAUSIBLE_ROWS + 5)]
    return "\n".join(rows + list(extra or [])) + "\n"


def _seed_legacy(data_dir: Path, ticks: dict[str, float]) -> None:
    import json

    p = catalog_path(data_dir)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(
        json.dumps(
            {
                "kind": "vayren.nse_equity_master",
                "version": 2,
                "source": "kite-instruments-nse",
                "fetched_at": "2026-12-18T00:00:00+00:00",
                "symbols": sorted(ticks),
                "ticks": ticks,
            }
        ),
        encoding="utf-8",
    )


def test_apply_fyers_master(tmp_path: Path) -> None:
    refresh_tick_master(tmp_path, fetch=lambda *_a, **_k: (_payload([_row("KEC", "0.05")]), {}))
    reg = TickSizeRegistry(catalog_path(tmp_path))
    out = apply_to_registry(reg, tmp_path)
    assert out["invalid"] is False
    assert reg.tick_size("KEC") == 0.05
    assert reg.status()["source"] == "fyers-symbol-master-nse-cm"


def test_source_conflict_excludes_symbol(tmp_path: Path) -> None:
    refresh_tick_master(tmp_path, fetch=lambda *_a, **_k: (_payload([_row("KEC", "0.05")]), {}))
    _seed_legacy(tmp_path, {"KEC": 0.01})  # disagrees with the FYERS master
    reg = TickSizeRegistry(catalog_path(tmp_path))
    out = apply_to_registry(reg, tmp_path)
    assert out["conflicts"] == 1
    assert reg.tick_size("KEC") is None, "conflict must fail closed, never pick one blindly"
    assert reg.status()["conflicts"] == 1


def test_stale_master_marks_registry_invalid(tmp_path: Path) -> None:
    refresh_tick_master(
        tmp_path,
        fetch=lambda *_a, **_k: (
            _payload([_row("KEC", "0.05", day="2026-01-01")], day="2026-01-01"),
            {},
        ),
    )
    reg = TickSizeRegistry(catalog_path(tmp_path))
    out = apply_to_registry(reg, tmp_path)
    assert out["stale"] is True and out["invalid"] is True
    assert reg.tick_size("KEC") is None
    assert reg.status()["invalid"] is True


def test_missing_master_invalid_no_default(tmp_path: Path) -> None:
    reg = TickSizeRegistry(catalog_path(tmp_path))
    out = apply_to_registry(reg, tmp_path)
    assert out["invalid"] is True
    assert reg.tick_size("KEC") is None
    assert not tick_master_path(tmp_path).exists()


def test_legacy_catalog_fallback_when_no_fyers_master(tmp_path: Path) -> None:
    _seed_legacy(tmp_path, {"KEC": 0.01})
    reg = TickSizeRegistry(catalog_path(tmp_path))
    out = apply_to_registry(reg, tmp_path)
    assert out["source"] == "legacy-catalog"
    assert reg.tick_size("KEC") == 0.01
