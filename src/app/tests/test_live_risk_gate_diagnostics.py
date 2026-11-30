"""A stale risk kernel must fail closed with an exact, auditable LIVE blocker.

Regression for the 2026-11-30 incident: EC2 ran new Python with a native
library built before the optional share-cap presence bits existed. The kernel
read the ``0.0`` ``None`` sentinel as a real limit, denied the policy, and the
UI showed an opaque ``live gate off: RISK_LIMITS_VALID`` next to a green
"Risk Engine Ready" row. These tests pin the fail-closed wording and the
UI/backend agreement.
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from app.services.live_trading_service import LiveTradingService  # noqa: E402

_STALE_REASON = (
    "native risk kernel is stale: optional share-cap presence is unsupported "
    "(rebuild libvayren_core and restart the backend)"
)


def _service(tmp_path: Path) -> LiveTradingService:
    return LiveTradingService(data_dir=str(tmp_path), strategy_dir=str(tmp_path))


def _connect(tmp_path: Path) -> LiveTradingService:
    service = _service(tmp_path)
    service.configure(
        strategy_name="OBR",
        symbols=("NSE:RELIANCE",),
        timeframe="30m",
        quantity=1.0,
        mode="LIVE",
    )
    service._broker_manager = None
    service._selection = SimpleNamespace(current=lambda: SimpleNamespace(name="fyers"))
    funds = {"available": 100_000.0, "used": 0.0, "total": 100_000.0}
    service._broker_view = lambda **_kw: {  # type: ignore[method-assign]
        "id": "fyers",
        "display": "FYERS",
        "connected": True,
        "status": "CONNECTED",
        "reason": "",
        "account_id": "ACC1",
        "configured": True,
        "funds": funds,
    }
    return service


def test_start_blocker_names_the_stale_kernel_and_policy_values(
    monkeypatch: Any, tmp_path: Path
) -> None:
    service = _connect(tmp_path)
    monkeypatch.delenv("RISK_LIMITS_VALID", raising=False)
    monkeypatch.setattr(
        "execution.broker.gates.risk_configuration_valid",
        lambda _policy: (False, (_STALE_REASON,)),
    )
    with patch.object(LiveTradingService, "_resolve_live_venue_id", return_value="fyers-live"):
        blockers = service._live_blockers()
    risk_blockers = [b for b in blockers if "RISK_LIMITS_VALID" in b]
    assert len(risk_blockers) == 1, blockers
    text = risk_blockers[0]
    assert "max_position_qty=UNCAPPED (DYNAMIC)" in text
    assert "max_order_qty=UNCAPPED (DYNAMIC)" in text
    assert _STALE_REASON in text


def test_snapshot_and_readiness_gate_never_paint_a_green_risk_row(
    monkeypatch: Any, tmp_path: Path
) -> None:
    service = _connect(tmp_path)
    monkeypatch.setattr(
        "execution.broker.gates.risk_configuration_valid",
        lambda _policy: (False, (_STALE_REASON,)),
    )
    snap = service.snapshot()
    assert snap["risk"]["configuration_valid"] is False
    assert snap["risk"]["configuration_reasons"] == [_STALE_REASON]
    assert snap["risk"]["status"] == "BLOCKED"
    assert snap["risk_state"] == "BLOCKED"

    gate = next(g for g in snap["gates"] if g["name"] == "Risk Engine Ready")
    assert gate["status"] == "BLOCKED"
    assert _STALE_REASON in gate["reason"]
    assert "UNCAPPED (DYNAMIC)" in gate["reason"]


def test_snapshot_reports_uncapped_policy_when_the_kernel_is_fresh(tmp_path: Path) -> None:
    service = _connect(tmp_path)
    snap = service.snapshot()
    assert snap["risk"]["configuration_valid"] is True
    assert snap["risk"]["configuration_reasons"] == []
    assert snap["risk"]["status"] == "READY"
    limits = {item[0]: item[1] for item in snap["risk"]["limits"]}
    assert limits["max_order_qty"] == "UNCAPPED (DYNAMIC)"
    assert limits["max_position_qty"] == "UNCAPPED (DYNAMIC)"
    assert snap["risk"]["policy"]["max_order_qty"] is None
    assert snap["risk"]["policy"]["max_position_qty"] is None
    gate = next(g for g in snap["gates"] if g["name"] == "Risk Engine Ready")
    assert gate["status"] == "READY"
