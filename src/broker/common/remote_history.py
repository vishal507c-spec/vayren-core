"""Read-only proxy client for fetching historical candles via EC2's broker session.

Lives under ``src/broker/common/`` so all network transport stays inside the
approved broker transport boundary without touching any EC2 candle database.
"""

from __future__ import annotations

import base64
import contextlib
import contextvars
import json
import os
import shlex
import socket
import ssl
import struct
import subprocess
import threading
import time
import urllib.parse
import uuid
from collections import deque
from collections.abc import Iterator
from datetime import UTC, date, datetime
from typing import Any

from broker.interfaces.historical import (
    HistoryRangeCapability,
    current_abort_controller,
    is_current_aborted,
    probe_history_capability,
)

_SUSPEND_REMOTE_PROXY: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "vayren_suspend_remote_proxy", default=False
)


@contextlib.contextmanager
def suspend_remote_proxy() -> Iterator[None]:
    """Suppress remote proxy lookups inside server-side snapshot projection."""
    token = _SUSPEND_REMOTE_PROXY.set(True)
    try:
        yield
    finally:
        _SUSPEND_REMOTE_PROXY.reset(token)


class _WsConn:
    """Minimal RFC 6455 stdlib WebSocket client (zero third-party dependencies)."""

    def __init__(self, url: str, *, open_timeout: float = 10.0) -> None:
        parsed = urllib.parse.urlparse(url)
        host = parsed.hostname or ""
        if not host:
            raise ValueError(f"Invalid WebSocket URL: {url!r}")
        use_tls = parsed.scheme == "wss"
        port = parsed.port or (443 if use_tls else 80)
        path = (parsed.path or "/") + (f"?{parsed.query}" if parsed.query else "")
        raw = socket.create_connection((host, port), timeout=open_timeout)
        try:
            sock: socket.socket = (
                ssl.create_default_context().wrap_socket(raw, server_hostname=host)
                if use_tls
                else raw
            )
        except Exception:
            raw.close()
            raise
        self._sock = sock
        self._buf = bytearray()
        try:
            key = base64.b64encode(os.urandom(16)).decode("ascii")
            host_hdr = parsed.netloc or host
            sock.sendall(
                (
                    f"GET {path} HTTP/1.1\r\n"
                    f"Host: {host_hdr}\r\n"
                    "Upgrade: websocket\r\n"
                    "Connection: Upgrade\r\n"
                    f"Sec-WebSocket-Key: {key}\r\n"
                    "Sec-WebSocket-Version: 13\r\n\r\n"
                ).encode("latin-1")
            )
            hdr = b""
            while b"\r\n\r\n" not in hdr:
                chunk = sock.recv(4096)
                if not chunk:
                    raise ConnectionError("WebSocket handshake closed by peer")
                hdr += chunk
                if len(hdr) > 16_384:
                    raise ConnectionError("WebSocket handshake headers too large")
            head, tail = hdr.split(b"\r\n\r\n", 1)
            if tail:
                self._buf.extend(tail)
            status = head.split(b"\r\n", 1)[0]
            if b"101" not in status:
                raise ConnectionError(f"WebSocket handshake rejected: {status!r}")
        except Exception:
            sock.close()
            raise

    def __enter__(self) -> _WsConn:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.abort_close()

    def close(self) -> None:
        self.abort_close()

    def abort_close(self) -> None:
        """Close the socket from any thread so blocked recv/send unblocks at once."""
        with contextlib.suppress(OSError):
            self._sock.shutdown(socket.SHUT_RDWR)
        with contextlib.suppress(OSError):
            self._sock.close()

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        length = len(payload)
        if length < 126:
            header = bytes([0x80 | (opcode & 0x0F), 0x80 | length])
        elif length < 65_536:
            header = bytes([0x80 | (opcode & 0x0F), 0x80 | 126]) + struct.pack("!H", length)
        else:
            header = bytes([0x80 | (opcode & 0x0F), 0x80 | 127]) + struct.pack("!Q", length)
        mask = os.urandom(4)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self._sock.sendall(header + mask + masked)

    def send(self, text: str) -> None:
        self._send_frame(0x1, text.encode("utf-8"))

    def _recv_exact(self, count: int) -> bytes:
        while len(self._buf) < count:
            try:
                chunk = self._sock.recv(max(4096, count - len(self._buf)))
            except TimeoutError:
                if is_current_aborted():
                    raise InterruptedError("Cancelled by user") from None
                raise
            if not chunk:
                raise ConnectionError("WebSocket closed by peer")
            self._buf.extend(chunk)
        out = bytes(self._buf[:count])
        del self._buf[:count]
        return out

    def recv(self, timeout: float = 10.0) -> str:
        deadline = time.monotonic() + max(0.05, float(timeout))
        fragments: list[bytes] = []
        while True:
            if is_current_aborted():
                raise InterruptedError("Cancelled by user")
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError("WebSocket receive timed out")
            self._sock.settimeout(min(0.25, rem))
            try:
                hdr = self._recv_exact(2)
            except TimeoutError:
                if is_current_aborted():
                    raise InterruptedError("Cancelled by user") from None
                if time.monotonic() >= deadline:
                    raise TimeoutError("WebSocket receive timed out") from None
                continue
            fin = (hdr[0] & 0x80) != 0
            opcode = hdr[0] & 0x0F
            masked = (hdr[1] & 0x80) != 0
            length = hdr[1] & 0x7F
            self._sock.settimeout(max(0.25, deadline - time.monotonic()))
            if length == 126:
                (length,) = struct.unpack("!H", self._recv_exact(2))
            elif length == 127:
                (length,) = struct.unpack("!Q", self._recv_exact(8))
            mask_key = self._recv_exact(4) if masked else b""
            payload = self._recv_exact(length) if length else b""
            if masked:
                payload = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))
            if opcode == 0x8:
                raise ConnectionError("WebSocket closed by server")
            if opcode == 0x9:
                with contextlib.suppress(OSError):
                    self._send_frame(0xA, payload[:125])
                continue
            if opcode == 0xA:
                continue
            if opcode in (0x1, 0x0):
                fragments.append(payload)
                if fin:
                    return b"".join(fragments).decode("utf-8")


class RemoteBrokerError(RuntimeError):
    """Preserves HTTP status / circuit-open metadata from the EC2 broker proxy."""

    def __init__(
        self,
        message: str,
        *,
        http_status: int | None = None,
        retry_after_s: float | None = None,
        retry_at: float | None = None,
        venue_code: Any = None,
        raw_error: str = "",
    ) -> None:
        super().__init__(message)
        self.http_status = http_status
        self.retry_after_s = retry_after_s
        self.retry_at = retry_at
        self.venue_code = venue_code
        self.raw_error = raw_error


def _error_text(payload: dict[str, Any], default: str) -> str:
    return str(payload.get("detail") or payload.get("message") or default)


def _remote_credentials() -> tuple[str, str] | None:
    if _SUSPEND_REMOTE_PROXY.get():
        return None
    url = os.environ.get("VAYREN_REMOTE_URL", "").strip()
    token = os.environ.get("VAYREN_REMOTE_TOKEN", "").strip()
    if not url or not token:
        return None
    return url, token


def _remote_snapshot_broker() -> tuple[str, str]:
    """Read ``broker_session`` from EC2's live snapshot (never touches DBs)."""
    if is_current_aborted():
        return "", "cancelled by user"
    creds = _remote_credentials()
    if creds is None:
        return "", ""
    url, token = creds
    ctrl = current_abort_controller()
    with _WsConn(url, open_timeout=10) as ws:
        closer_tok = ctrl.register_closer(ws.abort_close) if ctrl is not None else -1
        try:
            ws.send(
                json.dumps(
                    {
                        "type": "hello",
                        "v": 1,
                        "ts": datetime.now(UTC).isoformat(),
                        "payload": {"token": token, "client": "vayren-local-download"},
                    }
                )
            )
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline:
                if is_current_aborted():
                    return "", "cancelled by user"
                raw = ws.recv(timeout=max(1.0, deadline - time.monotonic()))
                msg = json.loads(raw)
                mtype = msg.get("type")
                payload = msg.get("payload") or {}
                if mtype == "error":
                    return "", _error_text(payload, "EC2 gateway error")
                if mtype == "snapshot":
                    snap = payload.get("snapshot") or {}
                    bs = snap.get("broker_session") or {}
                    return _session_verdict(bs)
        finally:
            if ctrl is not None:
                ctrl.unregister_closer(closer_tok)
    return "", "Timed out reading EC2 broker status"


def _ssh_broker_history(op: str, **params: Any) -> dict[str, Any]:
    """Read-only fallback over SSH when live EC2 gateway predates ``broker_history``."""
    host = os.environ.get("VAYREN_REMOTE_SSH_HOST", "vayren").strip() or "vayren"
    req_json = json.dumps({"op": op, **params})
    script = (
        "import json, sys\n"
        "sys.path.insert(0, '/home/ubuntu/vayren-core/src')\n"
        "from datetime import datetime\n"
        "from pathlib import Path\n"
        "from app.services.broker_manager import BrokerManager\n"
        "req = json.loads(sys.stdin.read())\n"
        "data_dir = '/home/ubuntu/.vayren/data'\n"
        "sel = json.loads((Path(data_dir) / 'broker_selection.json').read_text(encoding='utf-8'))\n"
        "bid = str(sel.get('name') or '').strip().lower()\n"
        "mgr = BrokerManager(data_dir)\n"
        "try:\n"
        "    ad = mgr.read_only_adapter(bid)\n"
        "    if ad is None:\n"
        "        print(json.dumps({'ok': False, 'error': f'No EC2 session for {bid}'}))\n"
        "    elif req['op'] == 'resolve_nse_symbols':\n"
        "        syms = [str(s).strip().upper() for s in (req.get('symbols') or [])\n"
        "                if str(s).strip()]\n"
        "        rows = (list(ad.resolve_nse_symbols(syms))\n"
        "                if hasattr(ad, 'resolve_nse_symbols') else list(ad.nse_instruments()))\n"
        "        wanted = set(syms)\n"
        "        if wanted:\n"
        "            rows = [r for r in rows\n"
        "                    if str(r.get('tradingsymbol') or '').strip().upper() in wanted]\n"
        "        print(json.dumps({'ok': True, 'broker_id': bid, 'rows': rows}))\n"
        "    elif req['op'] == 'fetch_candles':\n"
        "        s = datetime.fromisoformat(req['start_iso'])\n"
        "        e = datetime.fromisoformat(req['end_iso'])\n"
        "        raw = list(ad.fetch_candles(req['symbol'], req['interval'], s, e))\n"
        "        out = [\n"
        "            {\n"
        "                'date': (r['date'].isoformat() if isinstance(r.get('date'), datetime)\n"
        "                         else str(r.get('date') or '')),\n"
        "                'open': float(r['open']),\n"
        "                'high': float(r['high']),\n"
        "                'low': float(r['low']),\n"
        "                'close': float(r['close']),\n"
        "                'volume': int(r['volume']),\n"
        "            }\n"
        "            for r in raw\n"
        "        ]\n"
        "        print(json.dumps({'ok': True, 'broker_id': bid, 'candles': out}))\n"
        "except Exception as exc:\n"
        "    print(json.dumps({\n"
        "        'ok': False,\n"
        "        'broker_id': bid,\n"
        "        'http_status': getattr(exc, 'http_status', None),\n"
        "        'error': str(exc),\n"
        "        'retry_after_s': getattr(exc, 'retry_after_s', None),\n"
        "        'retry_at': getattr(exc, 'retry_at', None),\n"
        "    }))\n"
        "finally:\n"
        "    mgr._worker.stop()\n"
    )
    py_cmd = f"/home/ubuntu/vayren-core/.venv/bin/python -c {shlex.quote(script)}"
    if is_current_aborted():
        raise InterruptedError("Cancelled by user")
    proc = subprocess.Popen(
        [
            "ssh",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=10",
            host,
            f"cd /home/ubuntu/vayren-core && {py_cmd}",
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    ctrl = current_abort_controller()
    closer_tok = ctrl.register_closer(lambda: proc.kill()) if ctrl is not None else -1
    out_box: dict[str, str] = {}
    err_box: dict[str, Any] = {}
    done_ev = threading.Event()

    def _wait_proc() -> None:
        try:
            stdout_s, stderr_s = proc.communicate(input=req_json, timeout=60)
            out_box["stdout"] = stdout_s or ""
            out_box["stderr"] = stderr_s or ""
        except Exception as exc:
            err_box["exc"] = exc
        finally:
            done_ev.set()

    wt = threading.Thread(target=_wait_proc, name="vayren-ssh-rpc", daemon=True)
    wt.start()
    try:
        while not done_ev.wait(0.05):
            if is_current_aborted():
                with contextlib.suppress(OSError):
                    proc.kill()
                raise InterruptedError("Cancelled by user")
    finally:
        if ctrl is not None:
            ctrl.unregister_closer(closer_tok)
    if "exc" in err_box:
        with contextlib.suppress(OSError):
            proc.kill()
        raise err_box["exc"]
    stdout_text = out_box.get("stdout", "")
    stderr_text = out_box.get("stderr", "")
    if proc.returncode != 0:
        err_msg = stderr_text.strip() or stdout_text.strip()
        raise RuntimeError(f"EC2 SSH broker proxy failed: {err_msg}")
    lines = [ln.strip() for ln in stdout_text.splitlines() if ln.strip()]
    if not lines:
        raise RuntimeError("EC2 SSH broker proxy returned empty output")
    return dict(json.loads(lines[-1]))


_DEFAULT_REMOTE_GATEWAY_URL = "wss://ip-172-31-12-198.taila678c5.ts.net/vayren/v1"


def configure_remote_env_from_keyring(*, url: str | None = None) -> bool:
    """Opt-in loader for standalone background workers on Windows.

    Reads the desktop gateway bearer token from VAYREN's registered Windows
    Credential Manager slot (``remote-token.vayren-remote``) into process env
    without logging or persisting the token. Returns False if unavailable.
    """
    existing_tok = os.environ.get("VAYREN_REMOTE_TOKEN", "").strip()
    if existing_tok:
        if not os.environ.get("VAYREN_REMOTE_URL", "").strip():
            os.environ["VAYREN_REMOTE_URL"] = str(url or _DEFAULT_REMOTE_GATEWAY_URL).strip()
        return True
    try:
        from broker.common.credentials_store import _win_cred_read

        raw = _win_cred_read("remote-token.vayren-remote")
    except OSError:
        return False
    if not raw:
        return False
    try:
        token = raw.decode("utf-16-le")
    except UnicodeDecodeError:
        token = raw.decode("utf-8", errors="ignore")
    token = token.rstrip("\x00").strip()
    if len(token) < 16:
        return False
    os.environ["VAYREN_REMOTE_TOKEN"] = token
    if not os.environ.get("VAYREN_REMOTE_URL", "").strip():
        os.environ["VAYREN_REMOTE_URL"] = str(url or _DEFAULT_REMOTE_GATEWAY_URL).strip()
    return True


class _ActionSocketPool:
    """Thread-safe persistent WSS session pool for EC2 buffer/broker RPCs.

    Reuses one authenticated ``_WsConn`` per (url, token, socket-class) across
    multiple calls instead of opening a fresh TLS/WebSocket connection and full
    hello handshake for every single symbol or pull batch.
    """

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._conns: dict[tuple[str, str, int], tuple[threading.Lock, _WsConn | None]] = {}

    def _slot(self, key: tuple[str, str, int]) -> tuple[threading.Lock, _WsConn | None]:
        with self._guard:
            entry = self._conns.get(key)
            if entry is None:
                entry = (threading.Lock(), None)
                self._conns[key] = entry
            return entry

    def _set_conn(
        self, key: tuple[str, str, int], call_lock: threading.Lock, ws: _WsConn | None
    ) -> None:
        with self._guard:
            self._conns[key] = (call_lock, ws)

    def close_all(self) -> None:
        with self._guard:
            items = list(self._conns.values())
            self._conns.clear()
        for _lk, ws in items:
            if ws is not None:
                with contextlib.suppress(Exception):
                    ws.close()

    def __del__(self) -> None:
        with contextlib.suppress(Exception):
            self.close_all()

    def rpc(self, url: str, token: str, action: str, params: dict[str, Any]) -> dict[str, Any]:
        key = (url, token, id(_WsConn))
        call_lock, _ = self._slot(key)
        with call_lock:
            for attempt in range(2):
                _, ws = self._slot(key)
                reused = ws is not None
                if ws is None:
                    ws = _WsConn(url, open_timeout=10)
                    try:
                        ws.send(
                            json.dumps(
                                {
                                    "type": "hello",
                                    "v": 1,
                                    "ts": datetime.now(UTC).isoformat(),
                                    "payload": {"token": token, "client": "vayren-local-sync"},
                                }
                            )
                        )
                        welcome = json.loads(ws.recv(timeout=10))
                        if welcome.get("type") == "error":
                            raise RuntimeError(
                                _error_text(welcome.get("payload") or {}, "auth failed")
                            )
                        self._set_conn(key, call_lock, ws)
                    except Exception:
                        with contextlib.suppress(Exception):
                            ws.close()
                        self._set_conn(key, call_lock, None)
                        raise

                req_id = f"rc-{uuid.uuid4().hex[:12]}"
                ctrl = current_abort_controller()
                closer_tok = ctrl.register_closer(ws.abort_close) if ctrl is not None else -1
                try:
                    ws.send(
                        json.dumps(
                            {
                                "type": "command",
                                "v": 1,
                                "ts": datetime.now(UTC).isoformat(),
                                "request_id": req_id,
                                "payload": {
                                    "action": action,
                                    "params": dict(params),
                                },
                            }
                        )
                    )
                    deadline = time.monotonic() + 45.0
                    while time.monotonic() < deadline:
                        if is_current_aborted():
                            raise InterruptedError("Cancelled by user")
                        raw = ws.recv(timeout=max(1.0, deadline - time.monotonic()))
                        msg = json.loads(raw)
                        mtype = msg.get("type")
                        payload = msg.get("payload") or {}
                        msg_req_id = msg.get("request_id") or payload.get("request_id")
                        if mtype == "command_result" and msg_req_id == req_id:
                            nested = payload.get(action)
                            if isinstance(nested, dict):
                                return nested
                            return dict(payload) if isinstance(payload, dict) else {"ok": False}
                        if mtype == "error" and msg_req_id in (req_id, None):
                            code = str(payload.get("code") or "")
                            message = _error_text(payload, "remote command error")
                            if action == "broker_history" and code == "UNKNOWN_COMMAND":
                                op_name = str(params.get("op") or "")
                                if op_name != "status":
                                    return _ssh_broker_history(**params)
                            raise RemoteBrokerError(message, http_status=payload.get("http_status"))
                    raise TimeoutError(
                        f"Timed out waiting for remote {action} ({params.get('op', '')})"
                    )
                except (OSError, TimeoutError, ValueError, ConnectionError):
                    with contextlib.suppress(Exception):
                        ws.close()
                    self._set_conn(key, call_lock, None)
                    if reused and attempt == 0 and not is_current_aborted():
                        continue
                    raise
                except Exception:
                    with contextlib.suppress(Exception):
                        ws.close()
                    self._set_conn(key, call_lock, None)
                    raise
                finally:
                    if ctrl is not None:
                        ctrl.unregister_closer(closer_tok)
        raise TimeoutError(f"Timed out waiting for remote {action} ({params.get('op', '')})")


_ACTION_SOCKET_POOL = _ActionSocketPool()


def close_remote_sync_connections() -> None:
    """Close persistent pooled WebSocket RPC connections (called on app exit)."""
    _ACTION_SOCKET_POOL.close_all()


def _remote_action_rpc(action: str, **params: Any) -> dict[str, Any]:
    if is_current_aborted():
        raise InterruptedError("Cancelled by user")
    creds = _remote_credentials()
    if creds is None:
        raise RuntimeError("Remote broker URL/token not configured")
    url, token = creds
    return _ACTION_SOCKET_POOL.rpc(url, token, action, dict(params))


def _remote_rpc(op: str, **params: Any) -> dict[str, Any]:
    return _remote_action_rpc("broker_history", op=op, **params)


_REMOTE_STATUS_CACHE: tuple[float, str, str] | None = None
_SYNCED_SESSION: dict[str, Any] = {}
_SYNCED_INSTANCE_ID: str = ""
_SYNCED_VERSIONS: dict[str, int] = {}
_SYNCED_AT: float = 0.0


def update_authoritative_broker_session(
    session: dict[str, Any] | None, *, gateway_instance_id: str = ""
) -> bool:
    """Record the latest verified gateway broker_session for local panels.

    Rejects older out-of-order session versions within the same gateway
    instance so stale async responses cannot overwrite a connected session.
    """
    global _SYNCED_SESSION, _SYNCED_INSTANCE_ID, _SYNCED_AT, _REMOTE_STATUS_CACHE
    if session is None:
        _SYNCED_SESSION = {}
        _SYNCED_INSTANCE_ID = ""
        _SYNCED_VERSIONS.clear()
        _SYNCED_AT = 0.0
        _REMOTE_STATUS_CACHE = None
        return True
    if not isinstance(session, dict) or not session:
        return False
    inst = str(gateway_instance_id or "").strip()
    if inst and inst != _SYNCED_INSTANCE_ID:
        _SYNCED_INSTANCE_ID = inst
        _SYNCED_VERSIONS.clear()
    bid = str(session.get("broker_id") or "").strip().lower()
    version = int(session.get("version") or 0)
    if bid and version > 0:
        prev = _SYNCED_VERSIONS.get(bid, 0)
        if version < prev:
            return False
        _SYNCED_VERSIONS[bid] = version
    _SYNCED_SESSION = dict(session)
    _SYNCED_AT = time.monotonic()
    _REMOTE_STATUS_CACHE = None
    return True


def _session_verdict(bs: dict[str, Any]) -> tuple[str, str]:
    bid = str(bs.get("broker_id") or "").strip().lower()
    state = str(bs.get("state") or "").strip().upper()
    auth_valid = bs.get("auth_valid")
    last_verified = str(bs.get("last_verified") or "").strip()
    if (
        bid
        and bid != "paper"
        and (state == "CONNECTED" or (state == "DEGRADED" and auth_valid is True))
    ):
        return bid, ""
    if state in (
        "CHECKING",
        "VERIFYING",
        "CONNECTING",
        "RECONNECTING",
        "AUTHENTICATING",
        "CONFIGURING",
    ):
        suffix = f" (last verified: {last_verified})" if last_verified else ""
        return "", f"Checking broker session ({bid or 'broker'} is {state}){suffix}"
    return "", (f"Connect broker in SYSTEM — EC2 {bid or 'broker'} is {state or 'disconnected'}")


def remote_broker_status(*, max_age_s: float = 2.0, allow_network: bool = True) -> tuple[str, str]:
    """Return ``(broker_id, error)`` from EC2's connected broker."""
    global _REMOTE_STATUS_CACHE
    if _SUSPEND_REMOTE_PROXY.get():
        return "", ""
    # Prefer the live UI-synced authoritative gateway session whenever fresh so
    # Historical Download reads the exact verified session SYSTEM displays.
    if _SYNCED_SESSION and (time.monotonic() - _SYNCED_AT) <= 30.0:
        return _session_verdict(_SYNCED_SESSION)
    if _remote_credentials() is None:
        return "", ""
    now = time.monotonic()
    if _REMOTE_STATUS_CACHE is not None and (now - _REMOTE_STATUS_CACHE[0]) < max_age_s:
        return _REMOTE_STATUS_CACHE[1], _REMOTE_STATUS_CACHE[2]
    if not allow_network:
        if _REMOTE_STATUS_CACHE is not None:
            return _REMOTE_STATUS_CACHE[1], _REMOTE_STATUS_CACHE[2]
        return "", ""
    try:
        bid, err = _remote_snapshot_broker()
        _REMOTE_STATUS_CACHE = (now, bid, err)
        return bid, err
    except Exception as exc:
        err = f"Remote broker status unavailable: {exc}"
        _REMOTE_STATUS_CACHE = (now, "", err)
        return "", err


class RemoteBrokerHistoryAdapter:
    """Read-only proxy to EC2's connected broker for local desktop candle downloads."""

    def __init__(self) -> None:
        self._history_capability_cache: dict[
            tuple[str, date], tuple[HistoryRangeCapability, bool]
        ] = {}

    def resolve_nse_symbols(self, symbols: list[str]) -> list[dict[str, Any]]:
        res = _remote_rpc("resolve_nse_symbols", symbols=list(symbols))
        if not res.get("ok"):
            raise RemoteBrokerError(
                str(res.get("error") or "symbol resolution failed"),
                http_status=res.get("http_status"),
                retry_after_s=res.get("retry_after_s"),
                retry_at=res.get("retry_at"),
            )
        return list(res.get("rows") or [])

    def fetch_candles(
        self,
        symbol: str,
        interval: str,
        start: datetime,
        end: datetime,
        *,
        priority: int = 3,
    ) -> list[dict[str, Any]]:
        res = _remote_rpc(
            "fetch_candles",
            symbol=symbol,
            interval=interval,
            start_iso=start.isoformat(),
            end_iso=end.isoformat(),
            priority=int(priority),
        )
        if not res.get("ok"):
            raise RemoteBrokerError(
                str(res.get("error") or "historical fetch failed"),
                http_status=res.get("http_status"),
                retry_after_s=res.get("retry_after_s"),
                retry_at=res.get("retry_at"),
                venue_code=res.get("venue_code"),
                raw_error=str(res.get("raw_error") or ""),
            )
        out: list[dict[str, Any]] = []
        for row in res.get("candles") or []:
            out.append(
                {
                    "date": datetime.fromisoformat(str(row["date"])),
                    "open": float(row["open"]),
                    "high": float(row["high"]),
                    "low": float(row["low"]),
                    "close": float(row["close"]),
                    "volume": int(row["volume"]),
                }
            )
        return out

    def history_capability(
        self,
        interval: str,
        *,
        requested_from: datetime | None = None,
        requested_to: datetime | None = None,
        probe_symbol: str = "RELIANCE",
        broker_id: str = "",
        should_abort: Any = None,
    ) -> HistoryRangeCapability:
        """Dynamically determine EC2 remote broker history support for ``interval``."""
        if should_abort is not None and should_abort():
            return HistoryRangeCapability(
                broker_id=str(broker_id or "broker").strip().lower() or "broker",
                interval=str(interval or "15m"),
                proven=False,
                reason="Broker availability unknown (cancelled by user)",
                source="probe_failed",
            )
        bid, err = remote_broker_status(max_age_s=0.0)
        resolved_bid = str(broker_id or bid or "").strip().lower()
        if err or not resolved_bid:
            return HistoryRangeCapability(
                broker_id=resolved_bid or "broker",
                interval=str(interval or "15m"),
                proven=False,
                reason=f"Broker availability unknown ({err})"
                if err
                else "Broker availability unknown",
                source="remote_unavailable",
            )

        def _reset_remote_circuit() -> None:
            # EC2 _CommandCircuit trips after 3 consecutive broker_history errors;
            # read-only op="status" succeeds and resets failure count during range probing.
            if (should_abort is not None and should_abort()) or is_current_aborted():
                return
            with contextlib.suppress(Exception):
                _remote_rpc("status")

        return probe_history_capability(
            self.fetch_candles,
            broker_id=resolved_bid,
            interval=interval,
            requested_from=requested_from,
            requested_to=requested_to,
            probe_symbol=probe_symbol,
            on_validation_error=_reset_remote_circuit,
            cache=self._history_capability_cache,
            should_abort=should_abort,
        )


class RemoteCandleBufferClient:
    """WSS client for EC2's temporary closed-15m candle buffer (reuses pooled socket)."""

    def close(self) -> None:
        close_remote_sync_connections()

    def status(self) -> dict[str, Any]:
        return _remote_action_rpc("candle_buffer", op="status")

    def set_subscription(
        self,
        symbols: list[str],
        *,
        expected_version: int | None = None,
        source: str = "local-pc",
    ) -> dict[str, Any]:
        return _remote_action_rpc(
            "candle_buffer",
            op="set_subscription",
            symbols=list(symbols),
            expected_version=expected_version,
            source=source,
        )

    def pull_candles(
        self,
        *,
        symbols: list[str] | None = None,
        since_by_symbol: dict[str, str] | None = None,
        limit: int = 1500,
        include_status: bool = True,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "op": "pull_candles",
            "symbols": list(symbols) if symbols is not None else None,
            "since_by_symbol": dict(since_by_symbol) if since_by_symbol else {},
            "limit": int(limit),
        }
        if not include_status:
            payload["include_status"] = False
        return _remote_action_rpc("candle_buffer", **payload)

    def ack_candles(
        self,
        items: list[tuple[str, str]],
        *,
        ack_token: str = "",
        include_status: bool = True,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "op": "ack_candles",
            "items": [[sym, ts] for sym, ts in items],
            "ack_token": ack_token,
        }
        if not include_status:
            payload["include_status"] = False
        return _remote_action_rpc("candle_buffer", **payload)

    def pull_delta(
        self,
        *,
        symbols: list[str] | None = None,
        cursors: dict[str, int] | None = None,
        limit: int = 1500,
        include_pending: bool = True,
        include_status: bool = True,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "op": "pull_delta",
            "symbols": list(symbols) if symbols is not None else None,
            "cursors": {str(k).upper(): int(v) for k, v in (cursors or {}).items()},
            "limit": int(limit),
            "include_pending": bool(include_pending),
        }
        if not include_status:
            payload["include_status"] = False
        return _remote_action_rpc("candle_buffer", **payload)

    def reconcile_delta(
        self,
        *,
        symbols: list[str] | None = None,
        limit: int = 1500,
        include_status: bool = True,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "op": "reconcile_delta",
            "symbols": list(symbols) if symbols is not None else None,
            "limit": int(limit),
        }
        if not include_status:
            payload["include_status"] = False
        return _remote_action_rpc("candle_buffer", **payload)

    def ack_delta(
        self,
        *,
        batch_id: str,
        items: list[dict[str, Any]],
        digest: str = "",
        consumer_id: str = "",
        ack_token: str = "",
        include_status: bool = False,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "op": "ack_delta",
            "batch_id": str(batch_id),
            "items": list(items),
            "digest": str(digest),
            "consumer_id": str(consumer_id),
            "ack_token": str(ack_token),
        }
        if include_status:
            payload["include_status"] = True
        return _remote_action_rpc("candle_buffer", **payload)

    def wait_for_delta(
        self,
        *,
        symbols: list[str] | None = None,
        cursors: dict[str, int] | None = None,
        timeout_s: float = 5.0,
    ) -> dict[str, Any]:
        return _remote_action_rpc(
            "candle_buffer",
            op="wait_for_delta",
            symbols=list(symbols) if symbols is not None else None,
            cursors={str(k).upper(): int(v) for k, v in (cursors or {}).items()},
            timeout_s=float(timeout_s),
        )

    def acquire_worker_lease(
        self,
        *,
        consumer_id: str,
        mode: str = "v2",
        lease_seconds: int = 90,
    ) -> dict[str, Any]:
        return _remote_action_rpc(
            "candle_buffer",
            op="acquire_worker_lease",
            consumer_id=str(consumer_id),
            mode=str(mode),
            lease_seconds=int(lease_seconds),
        )

    def release_worker_lease(self, *, consumer_id: str) -> dict[str, Any]:
        return _remote_action_rpc(
            "candle_buffer",
            op="release_worker_lease",
            consumer_id=str(consumer_id),
        )

    def delta_status(self) -> dict[str, Any]:
        return _remote_action_rpc("candle_buffer", op="delta_status")

    def retention_dry_run(
        self,
        *,
        warmup_days: int = 30,
        retention_days: int = 7,
    ) -> dict[str, Any]:
        return _remote_action_rpc(
            "candle_buffer",
            op="retention_dry_run",
            warmup_days=int(warmup_days),
            retention_days=int(retention_days),
        )


class RemoteMarketStreamClient:
    """Persistent-WSS non-stealing quote/tick stream for the desktop MARKET chart.

    A background reader thread owns socket receives: gateway-pushed
    ``market_tick`` event frames accumulate in a deque that
    :meth:`poll_ticks` drains without a network round-trip, while command
    results resolve per-request futures. Against an older gateway that
    never pushes, ``poll_ticks`` falls back to the legacy request/response
    poll throttled to 250ms — degradation to the previous behaviour,
    never worse.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._send_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._ws: _WsConn | None = None
        self._ws_url: str = ""
        self._reader: threading.Thread | None = None
        self._stop_reader = threading.Event()
        self._pending: dict[str, tuple[threading.Event, dict[str, Any]]] = {}
        self._ticks: deque[dict[str, Any]] = deque(maxlen=4096)
        self._last_push_mono = 0.0
        self._last_rpc_poll_mono = 0.0

    def close(self) -> None:
        self._stop_reader.set()
        with self._lock:
            ws, self._ws = self._ws, None
            self._ws_url = ""
            reader = self._reader
            self._reader = None
        if ws is not None:
            ws.__exit__(None, None, None)
        if reader is not None and reader is not threading.current_thread():
            reader.join(timeout=1.0)
        with self._state_lock:
            pending = list(self._pending.values())
            self._pending.clear()
        for event, holder in pending:
            holder.setdefault("error", "market stream closed")
            event.set()

    def _drop_conn(self) -> None:
        self._stop_reader.set()
        with self._lock:
            ws, self._ws = self._ws, None
            self._ws_url = ""
        if ws is not None:
            with contextlib.suppress(Exception):
                ws.__exit__(None, None, None)

    def _reader_loop(self, ws: _WsConn) -> None:
        while not self._stop_reader.is_set():
            try:
                raw = ws.recv(timeout=2.0)
            except TimeoutError:
                continue
            except Exception:  # noqa: BLE001 - dead socket ends the reader
                break
            self._dispatch(raw)
        with self._state_lock:
            pending = list(self._pending.values())
            self._pending.clear()
        for event, holder in pending:
            holder.setdefault("error", "market stream connection lost")
            event.set()

    def _dispatch(self, raw: str) -> None:
        try:
            msg = json.loads(raw)
        except (ValueError, TypeError):
            return
        if not isinstance(msg, dict):
            return
        mtype = msg.get("type")
        payload = msg.get("payload") or {}
        if mtype == "event" and isinstance(payload, dict) and payload.get("kind") == "market_tick":
            ticks = payload.get("ticks") or ()
            with self._state_lock:
                for tick in ticks:
                    if isinstance(tick, dict):
                        self._ticks.append(tick)
                if ticks:
                    self._last_push_mono = time.monotonic()
            return
        msg_req_id = msg.get("request_id") or (
            payload.get("request_id") if isinstance(payload, dict) else None
        )
        if mtype == "command_result" and msg_req_id:
            with self._state_lock:
                entry = self._pending.pop(str(msg_req_id), None)
            if entry is not None:
                event, holder = entry
                holder["payload"] = payload
                event.set()
        elif mtype == "error" and msg_req_id:
            with self._state_lock:
                entry = self._pending.pop(str(msg_req_id), None)
            if entry is not None:
                event, holder = entry
                holder["error"] = payload
                event.set()

    def _ensure_conn_locked(self) -> _WsConn:
        creds = _remote_credentials()
        if creds is None:
            raise RuntimeError("Remote broker URL/token not configured")
        url, token = creds
        reader_alive = self._reader is not None and self._reader.is_alive()
        if self._ws is not None and self._ws_url == url and reader_alive:
            return self._ws
        if self._ws is not None:
            self._ws.__exit__(None, None, None)
            self._ws = None
        ws = _WsConn(url, open_timeout=10.0)
        try:
            ws.send(
                json.dumps(
                    {
                        "type": "hello",
                        "v": 1,
                        "ts": datetime.now(UTC).isoformat(),
                        "payload": {"token": token, "client": "vayren-market-stream"},
                    }
                )
            )
            welcome = json.loads(ws.recv(timeout=10.0))
            if welcome.get("type") == "error":
                raise RuntimeError(_error_text(welcome.get("payload") or {}, "auth failed"))
        except Exception:
            ws.__exit__(None, None, None)
            raise
        self._ws = ws
        self._ws_url = url
        self._stop_reader.clear()
        self._reader = threading.Thread(
            target=self._reader_loop, args=(ws,), name="market-stream-reader", daemon=True
        )
        self._reader.start()
        return ws

    def _rpc(self, op: str, **params: Any) -> dict[str, Any]:
        last_exc: Exception | None = None
        for attempt in range(2):
            try:
                with self._lock:
                    ws = self._ensure_conn_locked()
                req_id = f"ms-{uuid.uuid4().hex[:10]}"
                event = threading.Event()
                holder: dict[str, Any] = {}
                with self._state_lock:
                    self._pending[req_id] = (event, holder)
                try:
                    with self._send_lock:
                        ws.send(
                            json.dumps(
                                {
                                    "type": "command",
                                    "v": 1,
                                    "ts": datetime.now(UTC).isoformat(),
                                    "request_id": req_id,
                                    "payload": {
                                        "action": "market_stream",
                                        "params": {"op": op, **params},
                                    },
                                }
                            )
                        )
                except Exception:
                    with self._state_lock:
                        self._pending.pop(req_id, None)
                    raise
                if not event.wait(timeout=8.0):
                    with self._state_lock:
                        self._pending.pop(req_id, None)
                    raise TimeoutError("Timed out waiting for remote market_stream")
                if "error" in holder:
                    err_payload = holder.get("error") or {}
                    raise RemoteBrokerError(
                        _error_text(err_payload, "remote market_stream error"),
                        http_status=(
                            err_payload.get("http_status")
                            if isinstance(err_payload, dict)
                            else None
                        ),
                    )
                payload = holder.get("payload") or {}
                nested = payload.get("market_stream") if isinstance(payload, dict) else None
                if isinstance(nested, dict):
                    return nested
                return dict(payload) if isinstance(payload, dict) else {"ok": False}
            except RemoteBrokerError:
                raise
            except Exception as exc:
                last_exc = exc
                self._drop_conn()
                if attempt == 0:
                    continue
        assert last_exc is not None
        raise last_exc

    def status(self) -> dict[str, Any]:
        return self._rpc("status")

    def subscribe(self, symbol: str) -> dict[str, Any]:
        return self._rpc("subscribe", symbol=str(symbol).strip().upper())

    def poll_ticks(self, symbol: str) -> dict[str, Any]:
        sym = str(symbol).strip().upper()
        with self._state_lock:
            ticks = list(self._ticks)
            self._ticks.clear()
            last_push = self._last_push_mono
            last_rpc = self._last_rpc_poll_mono
        if ticks:
            return {
                "ok": True,
                "connected": True,
                "reason": "",
                "subscribed_symbol": sym,
                "data_age_s": None,
                "ticks": ticks,
            }
        now = time.monotonic()
        reader_alive = self._reader is not None and self._reader.is_alive()
        if reader_alive and now - last_push < 2.0:
            return {
                "ok": True,
                "connected": True,
                "reason": "",
                "subscribed_symbol": sym,
                "data_age_s": None,
                "ticks": [],
            }
        if reader_alive and now - last_rpc < 0.25:
            # Push silent so far (old gateway): throttle legacy RPC polls
            # to the previous 250ms cadence instead of spinning the socket.
            return {
                "ok": True,
                "connected": True,
                "reason": "",
                "subscribed_symbol": sym,
                "data_age_s": None,
                "ticks": [],
            }
        with self._state_lock:
            self._last_rpc_poll_mono = now
        return self._rpc("poll_ticks", symbol=sym)

    def unsubscribe(self) -> dict[str, Any]:
        with self._lock:
            if self._ws is None:
                return {"ok": True}
        try:
            return self._rpc("unsubscribe")
        finally:
            self.close()

    def unsubscribe_if_connected(self) -> None:
        """Close active stream without blocking app shutdown on offline handshakes."""
        if not self._lock.acquire(blocking=False):
            return
        has_ws = self._ws is not None or (self._reader is not None and self._reader.is_alive())
        self._lock.release()
        if has_ws:
            with contextlib.suppress(Exception):
                self.unsubscribe()


__all__ = [
    "RemoteBrokerError",
    "RemoteBrokerHistoryAdapter",
    "RemoteCandleBufferClient",
    "RemoteMarketStreamClient",
    "close_remote_sync_connections",
    "configure_remote_env_from_keyring",
    "remote_broker_status",
]
