"""Universal broker authentication contract tests (broker-agnostic auth).

Proves the ``broker.auth`` vocabulary: capability declaration (never
assumed credentials), secret-free results, the session lifecycle, and
structural conformance of venue adapters to ``BrokerAuthContract``.
No network, no SDKs, no secrets.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent.parent
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from broker.auth import (  # noqa: E402
    AccountIdentity,
    AuthCapability,
    AuthErrorCode,
    AuthField,
    AuthResult,
    BrokerAuthContract,
    ConnectionState,
    describe_schema,
    mask_secret,
    schema_keys,
)


class ScriptedAuthAdapter:
    """Minimal venue adapter shaped like a real one (Zerodha/FYERS parity)."""

    def __init__(self, schema: tuple[AuthField, ...]) -> None:
        self._schema = schema
        self._state = ConnectionState.DISCONNECTED
        self._session: dict[str, str] | None = None

    def broker_id(self) -> str:
        return "scripted"

    def display_name(self) -> str:
        return "Scripted"

    def authentication_schema(self) -> tuple[AuthField, ...]:
        return self._schema

    def auth_capabilities(self) -> tuple[AuthCapability, ...]:
        return (AuthCapability.API_KEY, AuthCapability.BROWSER_LOGIN)

    def connect(self) -> AuthResult:
        if self._session is None:
            return AuthResult(False, "scripted", "no session", AuthErrorCode.AUTH_REQUIRED.value)
        self._state = ConnectionState.CONNECTED
        return AuthResult(True, "scripted", "connected")

    def disconnect(self) -> AuthResult:
        self._session = None
        self._state = ConnectionState.DISCONNECTED
        return AuthResult(True, "scripted", "disconnected")

    def is_connected(self) -> bool:
        return self._state is ConnectionState.CONNECTED

    def connection_status(self) -> ConnectionState:
        return self._state

    def authenticate(self) -> AuthResult:
        self._session = {"access_token": "tok"}
        self._state = ConnectionState.CONNECTED
        return AuthResult(True, "scripted", "connected", account_id="AB1234")

    def refresh_session_if_supported(self) -> AuthResult:
        return AuthResult(
            False, "scripted", "refresh not supported", AuthErrorCode.SESSION_EXPIRED.value
        )

    def validate_credentials(self, values: dict[str, str]) -> str | None:
        for field in self._schema:
            if field.required and not values.get(field.key, "").strip():
                return f"{field.label} is required."
        return None

    def get_account_identity(self) -> AccountIdentity | None:
        if self._state is not ConnectionState.CONNECTED:
            return None
        return AccountIdentity(broker_id="scripted", account_id="AB1234", display_name="Scripted")

    def get_connection_metadata(self) -> dict[str, str]:
        return {"venue": "Scripted"}

    def secure_store_credentials(self, values: dict[str, str]) -> AuthResult:
        error = self.validate_credentials(values)
        if error is not None:
            return AuthResult(False, "scripted", error, AuthErrorCode.INVALID_CREDENTIALS.value)
        return AuthResult(True, "scripted", "configuration saved")

    def secure_store_session(self, session: dict[str, str]) -> AuthResult:
        if not session.get("access_token"):
            return AuthResult(False, "scripted", "empty session", AuthErrorCode.AUTH_REQUIRED.value)
        self._session = dict(session)
        return AuthResult(True, "scripted", "session stored")

    def load_session(self) -> dict[str, str] | None:
        return dict(self._session) if self._session else None

    def clear_session(self) -> AuthResult:
        self._session = None
        self._state = ConnectionState.DISCONNECTED
        return AuthResult(True, "scripted", "session cleared")


def _schema() -> tuple[AuthField, ...]:
    return (
        AuthField("app_id", "App ID", required=True, capabilities=("CLIENT_ID",)),
        AuthField("secret", "Secret", secret=True, required=True),
    )


def test_capability_vocabulary_covers_all_auth_models() -> None:
    names = {cap.value for cap in AuthCapability}
    for expected in (
        "API_KEY",
        "API_SECRET",
        "CLIENT_ID",
        "USERNAME",
        "PASSWORD",
        "TOTP",
        "ACCESS_TOKEN",
        "OAUTH",
        "AUTH_CODE",
        "REDIRECT_URI",
        "BROWSER_LOGIN",
        "SESSION_REFRESH",
        "CUSTOM",
    ):
        assert expected in names


def test_lifecycle_states_are_distinct() -> None:
    states = {state.value for state in ConnectionState}
    assert states == {
        "DISCONNECTED",
        "AUTH_REQUIRED",
        "AUTHENTICATING",
        "CONNECTED",
        "EXPIRED",
        "REAUTH_REQUIRED",
        "ERROR",
    }


def test_error_codes_are_canonical() -> None:
    codes = {code.value for code in AuthErrorCode}
    assert codes == {
        "AUTH_REQUIRED",
        "INVALID_CREDENTIALS",
        "AUTH_TIMEOUT",
        "REDIRECT_FAILED",
        "TOKEN_EXCHANGE_FAILED",
        "SESSION_EXPIRED",
        "CONNECTION_FAILED",
        "BROKER_UNAVAILABLE",
    }


def test_mask_secret_never_echoes_values() -> None:
    assert mask_secret("") == ""
    assert mask_secret("short") == "••••"
    masked = mask_secret("SUPER-SECRET-VALUE-12345")
    assert masked == "••••"
    for fragment in ("SUPE", "45", "SECRET", "12345"):
        assert fragment not in masked


def test_schema_helpers_carry_no_values() -> None:
    schema = _schema()
    assert schema_keys(schema) == ("app_id", "secret")
    projected = describe_schema(schema)
    assert projected[0]["key"] == "app_id"
    assert projected[0]["label"] == "App ID"
    assert projected[1]["secret"] is True
    blob = str(projected)
    assert "SECRET-VALUE" not in blob


def test_auth_results_carry_no_secrets() -> None:
    result = AuthResult(True, "scripted", "connected", account_id="AB1234")
    blob = str(result)
    for token in ("SECRET", "token=", "password"):
        assert token not in blob


def test_scripted_adapter_satisfies_the_contract() -> None:
    adapter = ScriptedAuthAdapter(_schema())
    assert isinstance(adapter, BrokerAuthContract)
    assert adapter.broker_id() == "scripted"
    assert adapter.display_name() == "Scripted"
    assert [f.key for f in adapter.authentication_schema()] == ["app_id", "secret"]
    assert adapter.connection_status() is ConnectionState.DISCONNECTED
    assert not adapter.is_connected()
    assert adapter.get_account_identity() is None

    assert adapter.validate_credentials({"app_id": "ID-1"}) == "Secret is required."
    assert adapter.validate_credentials({"app_id": "ID-1", "secret": "S"}) is None

    outcome = adapter.authenticate()
    assert outcome.ok and outcome.account_id == "AB1234"
    assert adapter.is_connected()
    identity = adapter.get_account_identity()
    assert identity is not None and identity.account_id == "AB1234"

    assert not adapter.refresh_session_if_supported().ok
    assert adapter.disconnect().ok
    assert not adapter.is_connected()
    assert adapter.connect().error_code == AuthErrorCode.AUTH_REQUIRED.value

    assert adapter.secure_store_session({}).error_code == AuthErrorCode.AUTH_REQUIRED.value
    assert adapter.secure_store_session({"access_token": "tok"}).ok
    assert adapter.load_session() == {"access_token": "tok"}
    assert adapter.clear_session().ok
    assert adapter.load_session() is None


# ── Smart FYERS Startup Auth, Single-Flight & HTTP 429 Cooldown Tests ───────


class _MemCredStore:
    def __init__(self, initial: dict[str, dict[str, str]] | None = None) -> None:
        self._data: dict[str, dict[str, str]] = {k: dict(v) for k, v in (initial or {}).items()}

    def load(self, service: str) -> dict[str, str] | None:
        row = self._data.get(service)
        return dict(row) if row is not None else None

    def save(self, service: str, values: dict[str, str]) -> None:
        self._data[service] = dict(values)

    def delete(self, service: str) -> None:
        self._data.pop(service, None)


def _wait_until(predicate: object, timeout_s: float = 3.0) -> bool:
    import time

    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if callable(predicate) and predicate():
            return True
        time.sleep(0.02)
    return bool(callable(predicate) and predicate())


def _fake_fyers_spec(
    *,
    validate_fn: object,
    auto_auth_fn: object,
) -> object:
    from unittest.mock import MagicMock

    from broker.management import BrokerSpec
    from broker.providers.fyers.live_auth import FyersSessionStore

    adapter = MagicMock()
    adapter.connected = True
    adapter.account.return_value = {"account_id": "XY12345"}
    adapter.funds.return_value = {"available": 1000.0, "used": 0.0, "total": 1000.0}
    adapter.positions.return_value = []
    adapter.orders.return_value = []
    flow = MagicMock()
    flow.validate.side_effect = validate_fn
    return BrokerSpec(
        broker_id="fyers",
        display_name="FYERS",
        config_service="vayren:fyers",
        session_service="vayren:fyers:session",
        required_config=("app_id", "secret"),
        key_field="app_id",
        secret_field="secret",
        build_adapter=lambda _k, _t, **_kw: adapter,
        build_flow=lambda: flow,
        build_session_store=lambda store, service: FyersSessionStore(store, service),
        auto_authenticate=auto_auth_fn,  # type: ignore[arg-type]
    )


def _make_manager(tmp_path: Path, store: _MemCredStore, spec: object) -> Any:
    from app.services.broker_manager import BrokerManager

    mgr = BrokerManager(
        tmp_path,
        credential_store=store,
        specs={"fyers": spec},  # type: ignore[dict-item]
    )
    mgr._desired["fyers"] = "CONNECTED"
    mgr._save_intents()
    return mgr


def test_startup_valid_session_skips_auto_auth_and_selenium(tmp_path: Path) -> None:
    """Valid saved token is reused directly with 0 auto-auth and 0 Selenium calls."""
    store = _MemCredStore(
        {
            "vayren:fyers": {"app_id": "APP-100", "secret": "SEC"},
            "vayren:fyers:session": {"access_token": "valid-tok", "app_id": "APP-100"},
        }
    )
    auto_calls: list[dict[str, object]] = []

    def _auto(cfg: dict[str, str], ss: object, **kw: object) -> tuple[bool, str]:
        auto_calls.append({"cfg": cfg, "kw": kw, "ss": ss})
        raise AssertionError("auto_auth must not be called when saved token is valid")

    spec = _fake_fyers_spec(
        validate_fn=lambda _k, _t: (True, "authenticated as XY12345"),
        auto_auth_fn=_auto,
    )
    mgr = _make_manager(tmp_path, store, spec)
    try:
        assert mgr.submit_check("fyers", passive=True) is True  # type: ignore[attr-defined]
        assert _wait_until(lambda: mgr.is_connected("fyers"))  # type: ignore[attr-defined]
        snap = mgr.get_session_snapshot("fyers")  # type: ignore[attr-defined]
        assert snap["state"] == "CONNECTED"
        assert snap["auth_valid"] is True
        assert auto_calls == []
    finally:
        mgr.stop_worker()  # type: ignore[attr-defined]


def test_startup_expired_session_authenticates_once_then_reuses(tmp_path: Path) -> None:
    """Expired session triggers one clean auto-login; next startup reuses token."""
    store = _MemCredStore(
        {
            "vayren:fyers": {"app_id": "APP-100", "secret": "SEC"},
            "vayren:fyers:session": {"access_token": "expired-tok", "app_id": "APP-100"},
        }
    )
    auto_calls: list[dict[str, object]] = []

    def _auto(_cfg: dict[str, str], ss: object, **kw: object) -> tuple[bool, str]:
        auto_calls.append(dict(kw))
        ss.save_token("fresh-tok", "ref", "APP-100")  # type: ignore[attr-defined]
        return True, "connected: authenticated as XY12345"

    def _validate(_k: str, token: str) -> tuple[bool, str]:
        if token == "fresh-tok":
            return True, "authenticated as XY12345"
        return False, "session expired or invalid (HTTP 401)"

    spec = _fake_fyers_spec(validate_fn=_validate, auto_auth_fn=_auto)
    mgr1 = _make_manager(tmp_path, store, spec)
    try:
        assert mgr1.submit_check("fyers", passive=True) is True  # type: ignore[attr-defined]
        assert _wait_until(lambda: mgr1.is_connected("fyers"))  # type: ignore[attr-defined]
        assert len(auto_calls) == 1
        assert auto_calls[0].get("allow_selenium_fallback") is False
        assert auto_calls[0].get("skip_validate") is True
    finally:
        mgr1.stop_worker()  # type: ignore[attr-defined]

    # Second startup on the same persisted store reuses fresh-tok with 0 new auth calls.
    mgr2 = _make_manager(tmp_path, store, spec)
    try:
        assert mgr2.submit_check("fyers", passive=True) is True  # type: ignore[attr-defined]
        assert _wait_until(lambda: mgr2.is_connected("fyers"))  # type: ignore[attr-defined]
        assert len(auto_calls) == 1
    finally:
        mgr2.stop_worker()  # type: ignore[attr-defined]


def test_fyers_spec_blocks_selenium_fallback_on_http_429(monkeypatch: object) -> None:
    """HTTP 429 from FyersAutoAuthEngine must never fall back to Selenium/chromedriver."""
    from broker.providers.fyers import spec as fyers_spec_mod

    api_calls: list[dict[str, object]] = []
    selenium_calls: list[int] = []

    class _FakeApiEngine:
        def __init__(self, _creds: object) -> None:
            pass

        def auto_login_possible(self) -> tuple[bool, str]:
            return True, "ready"

        def ensure_session(
            self, _store: object, *, skip_validate: bool = False
        ) -> tuple[bool, str]:
            api_calls.append({"skip_validate": skip_validate})
            return False, "FYERS login failed: rate limited by venue (HTTP 429, Retry-After=120s)"

    class _ForbidSelenium:
        def __init__(self, _creds: object) -> None:
            selenium_calls.append(1)
            raise AssertionError("FyersSeleniumAuthEngine must NEVER run on HTTP 429")

    monkeypatch.setattr(fyers_spec_mod, "FyersAutoAuthEngine", _FakeApiEngine)  # type: ignore[attr-defined]
    monkeypatch.setattr(fyers_spec_mod, "FyersSeleniumAuthEngine", _ForbidSelenium)  # type: ignore[attr-defined]

    spec = fyers_spec_mod.fyers_management_spec()
    auto_fn: Any = spec.auto_authenticate
    assert auto_fn is not None
    ok, msg = auto_fn(
        {
            "app_id": "APP-100",
            "secret": "SEC",
            "client_id": "XY12345",
            "totp_secret": "JBSWY3DPEHPK3PXP",
            "pin": "1234",
        },
        object(),
        allow_selenium_fallback=True,
        skip_validate=True,
    )
    assert ok is False
    assert "429" in msg
    assert api_calls == [{"skip_validate": True}]
    assert selenium_calls == []


def test_http_429_persists_cooldown_skips_second_startup_and_manual_bypasses(
    tmp_path: Path,
) -> None:
    """429 persists cooldown across restarts; passive startup skips; manual Connect bypasses."""
    store = _MemCredStore(
        {
            "vayren:fyers": {"app_id": "APP-100", "secret": "SEC"},
            "vayren:fyers:session": {"access_token": "expired-tok", "app_id": "APP-100"},
        }
    )
    attempts: list[dict[str, object]] = []
    mode = {"return_429": True}

    def _auto(_cfg: dict[str, str], ss: object, **kw: object) -> tuple[bool, str]:
        attempts.append(dict(kw))
        if mode["return_429"]:
            return (
                False,
                "FYERS login failed: rate limited by venue (HTTP 429, Retry-After=720s)",
            )
        ss.save_token("recovered-tok", "ref", "APP-100")  # type: ignore[attr-defined]
        return True, "connected: authenticated as XY12345"

    def _validate(_k: str, token: str) -> tuple[bool, str]:
        if token == "recovered-tok":
            return True, "authenticated as XY12345"
        return False, "session expired or invalid (HTTP 401)"

    spec = _fake_fyers_spec(validate_fn=_validate, auto_auth_fn=_auto)
    mgr1 = _make_manager(tmp_path, store, spec)
    try:
        assert mgr1.submit_check("fyers", passive=True) is True  # type: ignore[attr-defined]
        assert _wait_until(lambda: len(attempts) == 1)
        assert _wait_until(
            lambda: mgr1.get_session_snapshot("fyers")["state"] == "RATE_LIMITED"  # type: ignore[attr-defined]
        )
        snap1 = mgr1.get_session_snapshot("fyers")  # type: ignore[attr-defined]
        assert snap1["retry_after_s"] >= 700.0
        assert (tmp_path / "broker" / "auto_auth_cooldown.json").is_file()
    finally:
        mgr1.stop_worker()  # type: ignore[attr-defined]

    # Reopening the app (fresh BrokerManager) skips auto-auth while cooldown is active.
    mgr2 = _make_manager(tmp_path, store, spec)
    try:
        assert mgr2.submit_check("fyers", passive=True) is True  # type: ignore[attr-defined]
        assert _wait_until(
            lambda: "paused" in mgr2.state("fyers")["reason"].lower()  # type: ignore[attr-defined]
        )
        assert mgr2.get_session_snapshot("fyers")["state"] == "RATE_LIMITED"  # type: ignore[attr-defined]
        assert len(attempts) == 1, "passive restart must skip auto-auth during 429 cooldown"

        # Explicit user-initiated Connect bypasses passive cooldown and succeeds.
        mode["return_429"] = False
        ok, msg, _ = mgr2.connect_broker("fyers", {}, request_id="manual-1")  # type: ignore[attr-defined]
        assert ok is True, msg
        assert _wait_until(lambda: mgr2.is_connected("fyers"))  # type: ignore[attr-defined]
        assert len(attempts) == 2
        assert "allow_selenium_fallback" not in attempts[1]
    finally:
        mgr2.stop_worker()  # type: ignore[attr-defined]


def test_non_429_passive_failure_disables_selenium_and_applies_cooldown(tmp_path: Path) -> None:
    """Non-429 passive failure skips Selenium and cools down across restarts."""
    store = _MemCredStore({"vayren:fyers": {"app_id": "APP-100", "secret": "SEC"}})
    attempts: list[dict[str, object]] = []

    def _auto(_cfg: dict[str, str], _ss: object, **kw: object) -> tuple[bool, str]:
        attempts.append(dict(kw))
        return False, "temporary venue error"

    spec = _fake_fyers_spec(
        validate_fn=lambda _k, _t: (False, "session expired"),
        auto_auth_fn=_auto,
    )
    mgr1 = _make_manager(tmp_path, store, spec)
    try:
        assert mgr1.submit_check("fyers", passive=True) is True  # type: ignore[attr-defined]
        assert _wait_until(lambda: len(attempts) == 1)
        assert attempts[0].get("allow_selenium_fallback") is False
        assert _wait_until(
            lambda: mgr1.get_session_snapshot("fyers")["state"] == "LOGIN_REQUIRED"  # type: ignore[attr-defined]
        )
        assert (tmp_path / "broker" / "auto_auth_cooldown.json").is_file()
    finally:
        mgr1.stop_worker()  # type: ignore[attr-defined]

    mgr2 = _make_manager(tmp_path, store, spec)
    try:
        assert mgr2.submit_check("fyers", passive=True) is True  # type: ignore[attr-defined]
        assert _wait_until(
            lambda: "paused" in mgr2.state("fyers")["reason"].lower()  # type: ignore[attr-defined]
        )
        assert len(attempts) == 1
    finally:
        mgr2.stop_worker()  # type: ignore[attr-defined]


def test_submit_check_single_flight_deduplicates_rapid_requests(tmp_path: Path) -> None:
    """Rapid duplicate submit_check calls enqueue only one passive auth check."""
    import threading

    store = _MemCredStore({"vayren:fyers": {"app_id": "APP-100", "secret": "SEC"}})
    gate = threading.Event()
    calls: list[int] = []

    def _auto(_cfg: dict[str, str], _ss: object, **_kw: object) -> tuple[bool, str]:
        calls.append(1)
        gate.wait(timeout=2.0)
        return False, "temporary venue error"

    spec = _fake_fyers_spec(
        validate_fn=lambda _k, _t: (False, "session expired"),
        auto_auth_fn=_auto,
    )
    mgr = _make_manager(tmp_path, store, spec)
    try:
        first = mgr.submit_check("fyers", passive=True)  # type: ignore[attr-defined]
        second = mgr.submit_check("fyers", passive=True)  # type: ignore[attr-defined]
        third = mgr.submit_check("fyers", passive=True)  # type: ignore[attr-defined]
        assert first is True
        assert second is False
        assert third is False
        assert _wait_until(lambda: len(calls) == 1)
        gate.set()
        assert _wait_until(
            lambda: (
                mgr.state("fyers")["status"].value == "LOGIN_REQUIRED"  # type: ignore[attr-defined]
                and "temporary venue error" in mgr.state("fyers")["reason"].lower()
            )  # type: ignore[attr-defined]
        )
        assert len(calls) == 1
    finally:
        gate.set()
        mgr.stop_worker()  # type: ignore[attr-defined]
