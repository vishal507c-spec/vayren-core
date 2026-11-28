"""Phase-3 service wiring — broker capital feeds the risk engine.

* LIVE + connected broker funds → engine carries broker available capital,
  sizing READY, snapshot exposes the full pipeline.
* LIVE + connected broker without funds → NOT READY, engine zeroed, START
  blocked with a capital reason (never a silent fallback).
* PAPER → simulated basis, sizing READY.
* Watchlist sizing runs only on valid capital (no fake qty).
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


def _service(tmp_path: Path) -> LiveTradingService:
    return LiveTradingService(data_dir=str(tmp_path), strategy_dir=str(tmp_path))


def _view(*, connected=True, available=None) -> dict:
    funds = {} if available is None else {"available": available, "used": 0.0, "total": available}
    return {
        "id": "fyers",
        "display": "FYERS",
        "connected": connected,
        "status": "CONNECTED" if connected else "DISCONNECTED",
        "reason": "",
        "account_id": "ACC1" if connected else "",
        "configured": True,
        "funds": funds,
    }


def test_live_feeds_broker_capital_into_engine(tmp_path: Path) -> None:
    service = _service(tmp_path)
    service.configure(mode="LIVE")
    service._refresh_risk_capital(_view(available=100_000.0))
    assert service._risk_capital is not None
    assert service._risk_capital.available == 100_000.0
    assert service._risk_capital.source == "broker"
    assert service._risk_engine.raw_capital == 100_000.0
    assert service._risk_engine.effective_capital == 400_000.0
    assert service._risk_engine.max_allowed_risk == 600.0
    assert service._risk_status == "READY"


def test_live_without_funds_is_not_ready_and_zeroed(tmp_path: Path) -> None:
    service = _service(tmp_path)
    service.configure(mode="LIVE")
    service._refresh_risk_capital(_view(available=None))
    assert service._risk_capital is None
    assert service._risk_engine.raw_capital == 0.0
    assert service._risk_status == "NOT READY"
    assert service._risk_reason == "BROKER_CAPITAL_UNAVAILABLE"


def test_live_blocker_names_missing_capital(tmp_path: Path) -> None:
    service = _service(tmp_path)
    service.configure(
        strategy_name="OBR",
        symbols=("NSE:RELIANCE",),
        timeframe="30m",
        quantity=10.0,
        mode="LIVE",
    )
    service._broker_manager = None
    service._selection = SimpleNamespace(current=lambda: SimpleNamespace(name="fyers"))
    # Simulate a connected venue whose funds leg is missing.
    service._broker_view = lambda: _view(connected=True, available=None)  # type: ignore[method-assign]
    with patch.object(LiveTradingService, "_resolve_live_venue_id", return_value="fyers-live"):
        blockers = service._live_blockers()
    assert any("broker capital unavailable" in b for b in blockers), blockers


def test_build_sessions_never_couples_config_quantity_to_risk_caps(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """Non-regression: default config.quantity=1.0 must never cap strategy RiskPolicy at 1 share."""
    from broker.providers.fyers.session_adapter import FyersSessionAdapter

    service = _service(tmp_path)
    service.configure(strategy_name="OBR C1C4")
    service.configure(
        symbols=("NSE:SAGILITY", "NSE:VIKRAN", "NSE:IFCI"),
        timeframe="30m",
        quantity=1.0,
        mode="LIVE",
    )
    service.confirm_live_execution()
    monkeypatch.setattr(service, "_resolve_live_venue_id", lambda *_a, **_kw: "fyers:live")
    monkeypatch.setattr(service, "_probe_live_venue", lambda *_a, **_kw: {})
    monkeypatch.setattr(service, "_verify_live_session_fresh", lambda *_a, **_kw: ())
    monkeypatch.setattr(
        service,
        "_load_history",
        lambda _sym, _tf: (),
    )
    monkeypatch.setattr(
        service._repository,
        "list_symbols",
        lambda: [],
    )
    service._live_broker_capital = lambda *_a, **_kw: None  # type: ignore[method-assign]

    class _DummyTransport:
        def get_json(self, url: str, headers: Any = None) -> dict[str, Any]:
            _ = headers
            if "funds" in url:
                return {
                    "s": "ok",
                    "code": 200,
                    "fund_limit": [
                        {"id": 10, "title": "Available Balance", "equityAmount": 171.60}
                    ],
                }
            if "positions" in url:
                return {"s": "ok", "code": 200, "netPositions": []}
            if "orders" in url:
                return {"s": "ok", "code": 200, "orderBook": []}
            return {"s": "ok", "code": 200, "data": {"fy_id": "XV29244"}}

        def post_json(self, url: str, payload: Any, headers: Any = None) -> dict[str, Any]:
            _ = url, payload, headers
            return {"s": "ok", "code": 200}

        def put_json(self, url: str, payload: Any, headers: Any = None) -> dict[str, Any]:
            _ = url, payload, headers
            return {"s": "ok", "code": 200}

        def delete_json(self, url: str, payload: Any = None, headers: Any = None) -> dict[str, Any]:
            _ = url, payload, headers
            return {"s": "ok", "code": 200}

    from execution.modes import ExecutionMode

    adapter = FyersSessionAdapter(
        app_id="T", access_token="T", transport=_DummyTransport(), enable_order_ws=False
    )
    adapter.connect()
    monkeypatch.setattr(
        "execution.runtime.session.resolve_broker",
        lambda *_a, **_kw: (adapter, ExecutionMode.LIVE, ()),
    )
    try:
        # Directly inspect constructed policies through _build_sessions -> stop cleanly.
        service._build_sessions()
        assert set(service._sessions.keys()) == {"NSE:SAGILITY", "NSE:VIKRAN", "NSE:IFCI"}
        for sym, sess in service._sessions.items():
            assert sess._risk.policy.max_order_qty is None, sym
            assert sess._risk.policy.max_position_qty is None, sym
        snap = service.snapshot()
        limits = {item[0]: item[1] for item in snap["risk"]["limits"]}
        assert limits["max_order_qty"] == "UNCAPPED (DYNAMIC)"
        assert limits["max_position_qty"] == "UNCAPPED (DYNAMIC)"
    finally:
        for sess in service._sessions.values():
            sess.stop(disconnect_broker=False)
