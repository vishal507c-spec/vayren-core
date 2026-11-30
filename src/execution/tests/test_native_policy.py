"""Contract tests for execution.broker.native_policy (retries, limiter, backoff, clocks)."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from execution.broker import native_policy as np  # noqa: E402


def test_retry_kind_enum() -> None:
    assert np.RetryKind.RETRY_SAFE == 0
    assert np.RetryKind.DO_NOT_RETRY == 1
    assert np.RetryKind.RECONCILE_FIRST == 2


def test_native_retry_kind() -> None:
    # Kernel classifies operations
    assert isinstance(np.native_retry_kind("GET /orders"), np.RetryKind)


def test_native_limiter_problem() -> None:
    # Usable configuration -> empty string
    assert np.native_limiter_problem(max_requests=10, window_seconds=1.0) == ""

    # Unusable configuration -> reports reason
    problem = np.native_limiter_problem(max_requests=0, window_seconds=1.0)
    assert len(problem) > 0
    assert "positive" in problem.lower()


def test_native_clock_ok() -> None:
    # Within drift
    assert np.native_clock_ok(local=100.0, reference=100.5, max_drift=1.0, readable=True) is True

    # Beyond drift
    assert np.native_clock_ok(local=100.0, reference=105.0, max_drift=1.0, readable=True) is False


def test_native_backoff_delay() -> None:
    delay = np.native_backoff_delay(base_seconds=1.0, factor=2.0, max_seconds=10.0, attempt=1)
    assert delay >= 1.0
    assert delay <= 10.0


def test_native_exhausted() -> None:
    assert np.native_exhausted(attempts_made=3, max_attempts=3) is True
    assert np.native_exhausted(attempts_made=1, max_attempts=3) is False


def test_uncapped_risk_configuration_valid_and_explicit_cap_validation() -> None:
    from execution.broker.gates import risk_configuration_valid
    from risk.models import RiskPolicy

    ok_uncapped, reasons_uncapped = risk_configuration_valid(RiskPolicy())
    assert ok_uncapped is True
    assert reasons_uncapped == ()

    bad_zero, reasons_zero = risk_configuration_valid(RiskPolicy(max_order_qty=0.0))
    assert bad_zero is False
    assert any("max_order_qty must be positive" in r for r in reasons_zero)

    bad_order_gt_pos, reasons_rel = risk_configuration_valid(
        RiskPolicy(max_order_qty=50.0, max_position_qty=10.0)
    )
    assert bad_order_gt_pos is False
    assert "max_order_qty exceeds max_position_qty" in reasons_rel

    ok_caps, reasons_caps = risk_configuration_valid(
        RiskPolicy(max_order_qty=10.0, max_position_qty=100.0)
    )
    assert ok_caps is True
    assert reasons_caps == ()


def test_risk_feature_handshake_is_advertised() -> None:
    """The current kernel must advertise optional share-cap presence bits."""
    assert np.RISK_FEATURES & np.RISK_FEATURE_OPTIONAL_QTY_CAPS


def test_risk_feature_handshake_distinguishes_old_and_new_libraries() -> None:
    """No export (19-Nov DLL) and export-without-bit both read as no features."""
    assert np._risk_features(SimpleNamespace()) == 0
    assert np._risk_features(SimpleNamespace(vy_cer_risk_features=lambda: 0)) == 0
    fresh = SimpleNamespace(
        vy_cer_risk_features=lambda: np.RISK_FEATURE_OPTIONAL_QTY_CAPS,
    )
    assert np._risk_features(fresh) & np.RISK_FEATURE_OPTIONAL_QTY_CAPS


def test_stale_native_risk_kernel_fails_closed(monkeypatch: Any) -> None:
    """A library without the feature bit must never be trusted with `None` caps."""
    from execution.broker.gates import risk_configuration_valid
    from risk.models import RiskPolicy

    monkeypatch.setattr(np, "RISK_FEATURES", 0)
    reasons = np.native_risk_reasons(
        max_position_qty=None,
        max_order_qty=None,
        max_notional=None,
        max_exposure_pct=None,
        daily_loss_limit=None,
        strategy_loss_limit=None,
        cooldown_seconds=0.0,
        max_orders_per_day=None,
        require_fresh_data_seconds=60.0,
    )
    assert len(reasons) == 1
    assert "native risk kernel is stale" in reasons[0]
    assert "rebuild libvayren_core" in reasons[0]
    assert risk_configuration_valid(RiskPolicy())[0] is False
