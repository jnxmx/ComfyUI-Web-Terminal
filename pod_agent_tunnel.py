"""Pod-side native comfy-agent loopback gate, cloud LLM MITM tunnel, and chat-only sync."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import functools
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import secrets
import shutil
import sqlite3
import ssl
import subprocess
import sys
import sysconfig
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Callable, Optional

from aiohttp import WSMsgType, streams as aiohttp_streams, web
from multidict import CIMultiDict, CIMultiDictProxy

logger = logging.getLogger("ComfyUI-Web-Terminal.pod_agent_tunnel")

TUNNEL_VERSION = "4"
AGENT_KEY_HEADER = "X-RP-Agent-Key"
DEFAULT_AGENT_DIR = Path("/workspace/ComfyUI/user/__agent")
KEY_FILENAME = ".rp_agent_key"
MODE_FILENAME = ".rp_agent_mode.json"
USER_PROFILE_FILENAME = ".rp_cloud_user.json"
GUEST_OFFLINE_API_KEY = "rp_guest_offline_key"

AGENT_ROUTE_PREFIXES = ("/api/agent", "/api/workflows")
_FORWARDED_HEADER_KEYS = frozenset(
    {"forwarded", "x-forwarded-for", "x-forwarded-host", "x-forwarded-proto", "x-real-ip"}
)
_LOCALHOST_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "[::1]"})
_INTERCEPTED_CLOUD_HOSTS = frozenset({"cloud.comfy.org", "api.comfy.org"})
_REGISTRY_PASSTHROUGH_PREFIXES = ("/nodes", "/publishers", "/comfy-nodes", "/bulk/nodes")
_REGISTRY_SKIP_REQ_HEADERS = frozenset(
    {
        "host",
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailers",
        "transfer-encoding",
        "upgrade",
        "content-length",
        "accept-encoding",
    }
)


def _is_registry_passthrough_path(path: str) -> bool:
    return any(path == p or path.startswith(p + "/") for p in _REGISTRY_PASSTHROUGH_PREFIXES)
_TRUSTED_V4_NETS = (
    ipaddress.ip_network("127.0.0.0/8"),     # loopback
    ipaddress.ip_network("10.0.0.0/8"),      # RFC1918
    ipaddress.ip_network("172.16.0.0/12"),   # RFC1918
    ipaddress.ip_network("192.168.0.0/16"),  # RFC1918
    ipaddress.ip_network("169.254.0.0/16"),  # link-local
    ipaddress.ip_network("100.64.0.0/10"),   # Tailscale CGNAT
)
_TRUSTED_V6_NETS = (
    ipaddress.ip_network("::1/128"),         # loopback
    ipaddress.ip_network("fc00::/7"),        # ULA / Tailscale v6
    ipaddress.ip_network("fe80::/10"),       # link-local
)

CHAT_SYNC_TABLES = ("agent_threads", "agent_messages", "agent_tool_calls", "agent_asks")


def _is_agent_path(path: str) -> bool:
    return any(path == p or path.startswith(p + "/") for p in AGENT_ROUTE_PREFIXES)


def _host_without_port(host_header: str) -> str:
    raw = (host_header or "").strip().lower()
    if raw.startswith("["):
        end = raw.find("]")
        return raw[: end + 1] if end != -1 else raw
    return raw.split(":", 1)[0]


def is_trusted_private_remote(remote: Optional[str]) -> bool:
    """Return True if remote IP is loopback, RFC1918 LAN, link-local, ULA, or Tailscale CGNAT."""
    if not remote:
        return False
    raw = remote.strip()
    if not raw:
        return False
    if "%" in raw:
        raw = raw.split("%", 1)[0]
    try:
        ip = ipaddress.ip_address(raw)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if isinstance(ip, ipaddress.IPv4Address):
        return any(ip in net for net in _TRUSTED_V4_NETS)
    return any(ip in net for net in _TRUSTED_V6_NETS)


def _default_agent_dir() -> Path:
    try:
        import folder_paths  # type: ignore

        base = folder_paths.get_system_user_directory("agent")
        if base:
            return Path(base)
    except Exception:
        pass
    env_dir = os.environ.get("AGENT_DATA_DIR", "").strip()
    if env_dir:
        return Path(env_dir)
    if DEFAULT_AGENT_DIR.parent.exists():
        return DEFAULT_AGENT_DIR
    return Path.cwd() / "user" / "__agent"


def ensure_agent_key(agent_dir: Optional[Path] = None) -> str:
    """Return or create the per-pod shared secret key for agent & tunnel routes."""
    base = agent_dir or _default_agent_dir()
    base.mkdir(parents=True, exist_ok=True)
    key_path = base / KEY_FILENAME
    try:
        existing = key_path.read_text(encoding="utf-8").strip()
        if len(existing) >= 24:
            return existing
    except OSError:
        pass
    key = secrets.token_urlsafe(32)
    fd, tmp_name = tempfile.mkstemp(prefix=".rp_key.", dir=str(base))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(key + "\n")
        if os.name == "posix":
            os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, key_path)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise
    return key


def _load_passthrough_mode(agent_dir: Optional[Path] = None) -> bool:
    """Restore persisted passthrough mode from disk (defaults to False on first boot)."""
    base = agent_dir or _default_agent_dir()
    mode_path = base / MODE_FILENAME
    try:
        raw = mode_path.read_text(encoding="utf-8")
        data = json.loads(raw)
        if isinstance(data, dict):
            return bool(data.get("passthrough", False))
    except (OSError, ValueError, TypeError):
        pass
    return False


def _save_passthrough_mode(agent_dir: Optional[Path], passthrough: bool) -> None:
    """Persist passthrough mode atomically so pod restarts preserve Comfy Cloud selection."""
    base = agent_dir or _default_agent_dir()
    base.mkdir(parents=True, exist_ok=True)
    mode_path = base / MODE_FILENAME
    fd, tmp_name = tempfile.mkstemp(prefix=".rp_mode.", dir=str(base))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"passthrough": bool(passthrough)}, fh)
            fh.write("\n")
        if os.name == "posix":
            os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, mode_path)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        logger.debug("Failed to persist passthrough mode to %s", mode_path, exc_info=True)


def _find_comfy_bin() -> Optional[str]:
    scripts_dir = sysconfig.get_path("scripts") or ""
    exe = ".exe" if os.name == "nt" else ""
    candidates: list[str] = []
    for base in (scripts_dir, os.path.dirname(sys.executable), "/usr/local/bin"):
        if not base:
            continue
        for name in ("comfy-cli-slim" + exe, "comfy" + exe):
            cand = os.path.join(base, name)
            if cand not in candidates:
                candidates.append(cand)
    for path in candidates:
        if os.path.isfile(path):
            return path
    return shutil.which("comfy-cli-slim") or shutil.which("comfy")


def generate_ephemeral_certs(cert_dir: Path) -> tuple[Path, Path, Path]:
    """Generate a local Root CA and leaf certificate for cloud.comfy.org / api.comfy.org."""
    cert_dir.mkdir(parents=True, exist_ok=True)
    ca_key = cert_dir / "ca.key"
    ca_pem = cert_dir / "ca.pem"
    leaf_key = cert_dir / "leaf.key"
    leaf_csr = cert_dir / "leaf.csr"
    leaf_pem = cert_dir / "leaf.pem"
    ext_cfg = cert_dir / "ext.cnf"

    if ca_pem.is_file() and leaf_pem.is_file() and leaf_key.is_file():
        return ca_pem, leaf_pem, leaf_key

    ext_cfg.write_text(
        "[req]\n"
        "distinguished_name=dn\n"
        "prompt=no\n"
        "[dn]\n"
        "CN=cloud.comfy.org\n"
        "[v3_ca]\n"
        "subjectKeyIdentifier=hash\n"
        "authorityKeyIdentifier=keyid:always,issuer\n"
        "basicConstraints=critical,CA:TRUE\n"
        "keyUsage=critical,digitalSignature,cRLSign,keyCertSign\n"
        "[v3_leaf]\n"
        "basicConstraints=CA:FALSE\n"
        "keyUsage=critical,digitalSignature,keyEncipherment\n"
        "extendedKeyUsage=serverAuth\n"
        "subjectAltName=DNS:cloud.comfy.org,DNS:api.comfy.org\n",
        encoding="utf-8",
    )

    subprocess.run(
        ["openssl", "genrsa", "-out", str(ca_key), "2048"],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-new",
            "-nodes",
            "-key",
            str(ca_key),
            "-sha256",
            "-days",
            "365",
            "-subj",
            "/CN=RunPod-Desktop Agent CA",
            "-config",
            str(ext_cfg),
            "-extensions",
            "v3_ca",
            "-out",
            str(ca_pem),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    subprocess.run(
        ["openssl", "genrsa", "-out", str(leaf_key), "2048"],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    subprocess.run(
        [
            "openssl",
            "req",
            "-new",
            "-key",
            str(leaf_key),
            "-config",
            str(ext_cfg),
            "-out",
            str(leaf_csr),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    subprocess.run(
        [
            "openssl",
            "x509",
            "-req",
            "-in",
            str(leaf_csr),
            "-CA",
            str(ca_pem),
            "-CAkey",
            str(ca_key),
            "-CAcreateserial",
            "-out",
            str(leaf_pem),
            "-days",
            "365",
            "-sha256",
            "-extfile",
            str(ext_cfg),
            "-extensions",
            "v3_leaf",
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    if os.name == "posix":
        os.chmod(ca_key, 0o600)
        os.chmod(leaf_key, 0o600)
    return ca_pem, leaf_pem, leaf_key


def _pem_sha1_thumbprint(ca_pem: Path) -> str:
    """Return uppercase SHA-1 thumbprint of a PEM certificate for Windows cert store checks."""
    der = ssl.PEM_cert_to_DER_cert(ca_pem.read_text(encoding="utf-8"))
    return hashlib.sha1(der).hexdigest().upper()


def _ensure_windows_ca_trusted(ca_pem: Path) -> bool:
    """Ensure the persistent MITM CA is trusted in Windows LocalMachine or CurrentUser Root."""
    if os.name != "nt" or not ca_pem.is_file():
        return True
    try:
        thumb = _pem_sha1_thumbprint(ca_pem)
    except Exception as exc:
        logger.warning("Failed to compute MITM CA thumbprint (%s): %s", ca_pem, exc)
        return False

    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    check_cmd = (
        f"if ((Test-Path 'Cert:\\LocalMachine\\Root\\{thumb}') -or "
        f"(Test-Path 'Cert:\\CurrentUser\\Root\\{thumb}')) {{ exit 0 }} else {{ exit 1 }}"
    )
    try:
        probe = subprocess.run(
            ["powershell", "-NoProfile", "-Command", check_cmd],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
            creationflags=creation_flags,
        )
        if probe.returncode == 0:
            return True
    except Exception:
        pass

    try:
        res = subprocess.run(
            ["certutil", "-f", "-addstore", "Root", str(ca_pem)],
            capture_output=True,
            text=True,
            timeout=15,
            creationflags=creation_flags,
        )
        if res.returncode == 0:
            logger.info("Installed MITM CA (%s) into Windows LocalMachine\\Root store.", thumb)
            return True
        err_msg = (res.stderr or res.stdout or "").strip()
    except Exception as exc:
        err_msg = str(exc)

    logger.warning(
        "MITM CA (%s) is not trusted in Windows Root store (%s). "
        "Run as Administrator: certutil -f -addstore Root \"%s\"",
        thumb,
        err_msg[:200],
        ca_pem,
    )
    return False


def _ensure_macos_ca_trusted(ca_pem: Path, leaf_pem: Optional[Path] = None) -> bool:
    """Ensure the persistent MITM CA is trusted in the macOS login keychain for Go crypto/x509."""
    if sys.platform != "darwin" or not ca_pem.is_file():
        return True
    verify_target = leaf_pem if (leaf_pem is not None and leaf_pem.is_file()) else ca_pem
    try:
        probe = subprocess.run(
            ["security", "verify-cert", "-c", str(verify_target), "-p", "ssl"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
        )
        if probe.returncode == 0:
            return True
    except Exception:
        pass

    if os.environ.get("RP_SKIP_MACOS_KEYCHAIN_PROMPT", "").strip().lower() in ("1", "true", "yes"):
        return False
    try:
        if str(ca_pem.resolve()).startswith(str(Path(tempfile.gettempdir()).resolve())):
            return False
    except Exception:
        pass

    keychain = Path.home() / "Library" / "Keychains" / "login.keychain-db"
    if not keychain.is_file():
        legacy_keychain = Path.home() / "Library" / "Keychains" / "login.keychain"
        if legacy_keychain.is_file():
            keychain = legacy_keychain
    manual_cmd = f'security add-trusted-cert -r trustRoot -p ssl -k ~/Library/Keychains/login.keychain-db "{ca_pem}"'
    try:
        res = subprocess.run(
            ["security", "add-trusted-cert", "-r", "trustRoot", "-p", "ssl", "-k", str(keychain), str(ca_pem)],
            capture_output=True,
            text=True,
            timeout=60,
        )
        if res.returncode == 0:
            logger.info("Installed MITM CA into macOS login keychain.")
            return True
        err_msg = (res.stderr or res.stdout or "").strip()
    except Exception as exc:
        err_msg = str(exc)

    logger.warning(
        "MITM CA is not trusted in macOS login keychain (%s). Run once in Terminal: %s",
        err_msg[:200],
        manual_cmd,
    )
    return False


def _build_ca_bundle(ca_pem: Path, cert_dir: Path) -> Path:
    """Build a combined CA bundle containing both the system CAs and our ephemeral MITM CA."""
    bundle_path = cert_dir / "ca_bundle.pem"
    chunks: list[bytes] = []
    seen: set[str] = set()
    candidates = [
        "/etc/ssl/certs/ca-certificates.crt",
        "/etc/pki/tls/certs/ca-bundle.crt",
        "/etc/ssl/cert.pem",
        ssl.get_default_verify_paths().cafile or "",
    ]
    try:
        import certifi  # type: ignore

        candidates.append(certifi.where())
    except Exception:
        pass
    for cand in candidates:
        if not cand or cand in seen:
            continue
        seen.add(cand)
        p = Path(cand)
        if p.is_file():
            with contextlib.suppress(OSError):
                chunks.append(p.read_bytes())
                break
    chunks.append(ca_pem.read_bytes())
    bundle_path.write_bytes(b"\n".join(chunks) + b"\n")
    return bundle_path


def _fail_pending_items(
    pending_items: list[tuple[asyncio.AbstractEventLoop, asyncio.Queue[dict[str, Any]]]],
    rpc_items: list[tuple[asyncio.AbstractEventLoop, asyncio.Future[dict[str, Any]]]],
    message: str,
) -> None:
    """Fail all queued LLM stream turns and RPC futures with a 503/RuntimeError."""
    for p_loop, queue in pending_items:
        with contextlib.suppress(Exception):
            p_loop.call_soon_threadsafe(
                queue.put_nowait,
                {"type": "llm_error", "status": 503, "message": message},
            )
    for r_loop, fut in rpc_items:
        with contextlib.suppress(Exception):
            r_loop.call_soon_threadsafe(
                lambda f=fut, msg=message: None if f.done() else f.set_exception(RuntimeError(msg))
            )


class TunnelHub:
    """Bridges incoming /v1/messages calls on the MITM proxy with the Desktop WS tunnel."""

    RECONNECT_WAIT_S: float = 8.0

    def __init__(self, *, passthrough: bool = False) -> None:
        self._lock = threading.Lock()
        self._main_loop: Optional[asyncio.AbstractEventLoop] = None
        self._ws: Optional[web.WebSocketResponse] = None
        self._passthrough: bool = bool(passthrough)
        self._pending: dict[str, tuple[asyncio.AbstractEventLoop, asyncio.Queue[dict[str, Any]]]] = {}
        self._local_handler: Optional[Callable[[dict[str, Any]], Any]] = None
        self._local_ready_fn: Optional[Callable[[], bool]] = None
        self._local_tasks: dict[str, tuple[asyncio.AbstractEventLoop, asyncio.Task[Any]]] = {}
        self._remote_capabilities: set[str] = set()
        self._rpc_pending: dict[str, tuple[asyncio.AbstractEventLoop, asyncio.Future[dict[str, Any]]]] = {}
        self._had_remote_ws: bool = False

    def set_local_handler(
        self,
        handler: Optional[Callable[[dict[str, Any]], Any]],
        *,
        is_ready: Optional[Callable[[], bool]] = None,
    ) -> None:
        with self._lock:
            self._local_handler = handler
            self._local_ready_fn = is_ready

    @property
    def had_remote_ws(self) -> bool:
        with self._lock:
            return self._had_remote_ws

    def can_use_local_handler(self) -> bool:
        with self._lock:
            handler = self._local_handler
            ready_fn = self._local_ready_fn
        if handler is None:
            return False
        if ready_fn is None:
            return True
        try:
            return bool(ready_fn())
        except Exception:
            return False

    @property
    def passthrough(self) -> bool:
        with self._lock:
            return self._passthrough

    def set_passthrough(self, enabled: bool) -> None:
        with self._lock:
            self._passthrough = bool(enabled)

    @property
    def is_connected(self) -> bool:
        with self._lock:
            return self._ws is not None and not self._ws.closed and self._main_loop is not None

    @property
    def supports_providers_rpc(self) -> bool:
        with self._lock:
            return (
                self._ws is not None
                and not self._ws.closed
                and self._main_loop is not None
                and "providers_rpc" in self._remote_capabilities
            )

    def set_remote_capabilities(self, caps: Any) -> None:
        clean: set[str] = set()
        if isinstance(caps, (list, tuple, set)):
            for item in caps:
                if isinstance(item, str) and item.strip():
                    clean.add(item.strip())
        with self._lock:
            self._remote_capabilities = clean

    def register_ws(self, loop: asyncio.AbstractEventLoop, ws: web.WebSocketResponse) -> Optional[web.WebSocketResponse]:
        pending_items: list[tuple[asyncio.AbstractEventLoop, asyncio.Queue[dict[str, Any]]]] = []
        rpc_items: list[tuple[asyncio.AbstractEventLoop, asyncio.Future[dict[str, Any]]]] = []
        with self._lock:
            old = self._ws
            self._main_loop = loop
            self._ws = ws
            self._had_remote_ws = True
            self._remote_capabilities = set()
            if old is not None and old is not ws:
                pending_items = list(self._pending.values())
                self._pending.clear()
                rpc_items = list(self._rpc_pending.values())
                self._rpc_pending.clear()
        if pending_items or rpc_items:
            _fail_pending_items(
                pending_items,
                rpc_items,
                "Desktop LLM tunnel replaced by newer connection",
            )
        return old if old is not ws else None

    def unregister_ws(self, ws: web.WebSocketResponse) -> None:
        pending_items: list[tuple[asyncio.AbstractEventLoop, asyncio.Queue[dict[str, Any]]]] = []
        rpc_items: list[tuple[asyncio.AbstractEventLoop, asyncio.Future[dict[str, Any]]]] = []
        with self._lock:
            if self._ws is ws:
                self._ws = None
                self._remote_capabilities = set()
                pending_items = list(self._pending.values())
                self._pending.clear()
                rpc_items = list(self._rpc_pending.values())
                self._rpc_pending.clear()
        if pending_items or rpc_items:
            _fail_pending_items(
                pending_items,
                rpc_items,
                "Desktop LLM tunnel disconnected",
            )

    def start_request(
        self,
        mitm_loop: asyncio.AbstractEventLoop,
        payload: dict[str, Any],
    ) -> tuple[str, asyncio.Queue[dict[str, Any]]]:
        req_id = uuid.uuid4().hex
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        with self._lock:
            ws = self._ws
            main_loop = self._main_loop
            local_handler = self._local_handler
            had_remote_ws = self._had_remote_ws
            if ws is not None and not ws.closed and main_loop is not None:
                self._pending[req_id] = (mitm_loop, queue)
                use_local = False
            else:
                use_local = True

        if use_local:
            if local_handler is None or not self.can_use_local_handler():
                msg = (
                    "Desktop LLM bridge is temporarily disconnected; retry shortly"
                    if had_remote_ws
                    else "RunPod-Desktop LLM tunnel is not connected"
                )
                raise RuntimeError(msg)

            async def _run_local() -> None:
                try:
                    async for chunk in local_handler(payload):  # type: ignore[misc]
                        if chunk:
                            await queue.put({"type": "llm_sse_chunk", "data": str(chunk)})
                    await queue.put({"type": "llm_done"})
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    await queue.put({"type": "llm_error", "status": 502, "message": str(exc)})
                finally:
                    with self._lock:
                        self._local_tasks.pop(req_id, None)

            task = mitm_loop.create_task(_run_local())
            with self._lock:
                self._local_tasks[req_id] = (mitm_loop, task)
            return req_id, queue

        assert ws is not None and main_loop is not None

        async def _send() -> None:
            if ws.closed:
                raise RuntimeError("WebSocket closed")
            await ws.send_str(json.dumps({"type": "llm_request", "id": req_id, "payload": payload}))

        fut = asyncio.run_coroutine_threadsafe(_send(), main_loop)
        try:
            fut.result(timeout=5.0)
        except Exception as exc:
            with self._lock:
                self._pending.pop(req_id, None)
            raise RuntimeError(f"Failed to send request over LLM tunnel: {exc}") from exc
        return req_id, queue

    def cancel_request(self, req_id: str) -> None:
        with self._lock:
            self._pending.pop(req_id, None)
            local_entry = self._local_tasks.pop(req_id, None)
            ws = self._ws
            main_loop = self._main_loop
        if local_entry is not None:
            t_loop, task = local_entry
            if not task.done() and not t_loop.is_closed():
                with contextlib.suppress(Exception):
                    t_loop.call_soon_threadsafe(task.cancel)
        if ws is not None and not ws.closed and main_loop is not None:
            with contextlib.suppress(Exception):
                asyncio.run_coroutine_threadsafe(
                    ws.send_str(json.dumps({"type": "llm_cancel", "id": req_id})),
                    main_loop,
                )

    async def request_rpc(
        self,
        req_type: str,
        payload: dict[str, Any],
        *,
        timeout: float = 30.0,
    ) -> dict[str, Any]:
        loop = asyncio.get_running_loop()
        rpc_id = uuid.uuid4().hex
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        with self._lock:
            ws = self._ws
            main_loop = self._main_loop
            if ws is None or ws.closed or main_loop is None:
                raise RuntimeError("Desktop LLM tunnel is not connected")
            self._rpc_pending[rpc_id] = (loop, fut)

        msg_str = json.dumps({"type": req_type, "id": rpc_id, **payload})
        try:
            if main_loop is loop:
                if ws.closed:
                    raise RuntimeError("WebSocket closed")
                await ws.send_str(msg_str)
            else:
                async def _send() -> None:
                    if ws.closed:
                        raise RuntimeError("WebSocket closed")
                    await ws.send_str(msg_str)

                send_fut = asyncio.run_coroutine_threadsafe(_send(), main_loop)
                await asyncio.wrap_future(send_fut)
            return await asyncio.wait_for(fut, timeout=timeout)
        finally:
            with self._lock:
                self._rpc_pending.pop(rpc_id, None)

    def dispatch_ws_frame(self, frame: dict[str, Any]) -> None:
        req_id = str(frame.get("id") or "")
        if not req_id:
            return
        ftype = frame.get("type")
        if ftype in ("providers_response", "select_response"):
            with self._lock:
                rpc_entry = self._rpc_pending.pop(req_id, None)
            if rpc_entry is not None:
                r_loop, fut = rpc_entry
                with contextlib.suppress(Exception):
                    r_loop.call_soon_threadsafe(
                        lambda f=fut, data=frame: None if f.done() else f.set_result(data)
                    )
            return
        with self._lock:
            entry = self._pending.get(req_id)
            if ftype in ("llm_done", "llm_error"):
                self._pending.pop(req_id, None)
        if entry is None:
            return
        p_loop, queue = entry
        with contextlib.suppress(Exception):
            p_loop.call_soon_threadsafe(queue.put_nowait, frame)


def _fetch_upstream_user_profile(
    target_host: str,
    fwd_headers: dict[str, str],
) -> Optional[dict[str, Any]]:
    """Query real upstream /api/user bypassing local HTTP(S)_PROXY."""
    url = f"https://{target_host}/api/user"
    req = urllib.request.Request(url, headers=fwd_headers, method="GET")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=5.0) as resp:
            if int(getattr(resp, "status", 200)) != 200:
                return None
            raw = resp.read().decode("utf-8", errors="replace")
        data = json.loads(raw)
        if isinstance(data, dict) and any(data.get(k) for k in ("id", "user_id", "uid")):
            return data
    except Exception:
        logger.debug("Upstream /api/user fetch failed for %s", target_host, exc_info=True)
    return None


def _forward_upstream_registry_request(
    target_host: str,
    method: str,
    path_qs: str,
    headers: dict[str, str],
    body: bytes,
) -> tuple[int, str, str, bytes]:
    """Forward public Comfy Node Registry requests upstream, bypassing local HTTP(S)_PROXY."""
    url = f"https://{target_host}{path_qs}"
    fwd_headers: dict[str, str] = {}
    for k, v in headers.items():
        kl = k.lower()
        if kl in _REGISTRY_SKIP_REQ_HEADERS:
            continue
        if kl == "x-api-key" and v.strip() == GUEST_OFFLINE_API_KEY:
            continue
        fwd_headers[k] = v
    if not any(k.lower() == "user-agent" for k in fwd_headers):
        fwd_headers["User-Agent"] = "RunPod-Desktop-MITM/1.0"
    data = body if (body and method not in ("GET", "HEAD")) else None
    req = urllib.request.Request(url, data=data, headers=fwd_headers, method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=15.0) as resp:
            status = int(getattr(resp, "status", 200))
            reason = str(getattr(resp, "reason", "OK") or "OK")
            ctype = resp.headers.get("Content-Type") or "application/json"
            return status, reason, ctype, resp.read()
    except urllib.error.HTTPError as exc:
        err_body = b""
        try:
            err_body = exc.read()
        except Exception:
            pass
        ctype = (exc.headers.get("Content-Type") if exc.headers else None) or "application/json"
        return int(exc.code), str(exc.reason or "Error"), ctype, err_body
    except Exception as exc:
        logger.warning("Upstream registry request failed (%s %s%s): %s", method, target_host, path_qs, exc)
        return (
            502,
            "Bad Gateway",
            "application/json",
            json.dumps({"error": f"Upstream registry request failed: {exc}"}).encode("utf-8"),
        )


def _extract_profile_id(profile: Optional[dict[str, Any]]) -> str:
    if not isinstance(profile, dict):
        return ""
    for key in ("id", "user_id", "uid"):
        val = str(profile.get(key) or "").strip()
        if val:
            return val
    return ""


def _load_cached_user_profile(agent_dir: Path) -> Optional[dict[str, Any]]:
    path = agent_dir / USER_PROFILE_FILENAME
    try:
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and _extract_profile_id(data):
                return data
    except Exception:
        pass
    return None


def _save_cached_user_profile(agent_dir: Path, profile: dict[str, Any]) -> None:
    uid = _extract_profile_id(profile)
    if not uid or uid == "local-user":
        return
    sanitized = {
        "id": str(profile.get("id") or uid),
        "user_id": str(profile.get("user_id") or uid),
        "uid": str(profile.get("uid") or uid),
    }
    try:
        agent_dir.mkdir(parents=True, exist_ok=True)
        path = agent_dir / USER_PROFILE_FILENAME
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(sanitized), encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except Exception:
        pass


class CloudMITMProxy:
    """Loopback HTTP CONNECT proxy intercepting only cloud.comfy.org / api.comfy.org."""

    _USER_PROFILE_TTL_S = 300.0

    def __init__(
        self,
        hub: TunnelHub,
        cert_dir: Path,
        *,
        user_profile: Optional[dict[str, Any]] = None,
        upstream_user_fetcher: Optional[Callable[[str, dict[str, str]], Optional[dict[str, Any]]]] = None,
        upstream_registry_fetcher: Optional[
            Callable[[str, str, str, dict[str, str], bytes], tuple[int, str, str, bytes]]
        ] = None,
        agent_dir: Optional[Path] = None,
    ) -> None:
        self.hub = hub
        self.cert_dir = cert_dir
        self.user_profile = user_profile or {
            "id": "local-user",
            "user_id": "local-user",
            "uid": "local-user",
            "email": "agent@local.pod",
            "name": "Cloud Agent",
            "workspace_id": "w-cloud-agent",
        }
        self._upstream_user_fetcher = upstream_user_fetcher
        self._upstream_registry_fetcher = upstream_registry_fetcher
        self._agent_dir = agent_dir
        self.ca_pem, self.leaf_pem, self.leaf_key = generate_ephemeral_certs(cert_dir)
        self.ca_bundle_pem = _build_ca_bundle(self.ca_pem, cert_dir)
        self.port: int = 0
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._server: Optional[asyncio.AbstractServer] = None
        self._client_tasks: set[asyncio.Task[Any]] = set()
        self._cloud_tasks: set[asyncio.Task[Any]] = set()
        self._cloud_writers: set[asyncio.StreamWriter] = set()
        self._user_profile_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._last_real_user_profile: Optional[dict[str, Any]] = (
            _load_cached_user_profile(agent_dir) if agent_dir is not None else None
        )
        self._served_owner_profile: Optional[dict[str, Any]] = None
        self._user_profile_lock = threading.Lock()
        self._ready = threading.Event()
        self._start_error: Optional[BaseException] = None

    def reset_owner_tracking(self) -> None:
        """Clear in-process served owner tracking after comfy-agent restarts."""
        with self._user_profile_lock:
            self._served_owner_profile = None
            self._user_profile_cache.clear()

    def start(self) -> int:
        if self._thread is not None and self._thread.is_alive():
            self._ready.wait(timeout=10.0)
            return self.port
        if os.name == "nt":
            _ensure_windows_ca_trusted(self.ca_pem)
        elif sys.platform == "darwin":
            _ensure_macos_ca_trusted(self.ca_pem, self.leaf_pem)
        self._ready.clear()
        self._start_error = None
        self._thread = threading.Thread(target=self._run_loop, name="rp-cloud-mitm", daemon=True)
        self._thread.start()
        if not self._ready.wait(timeout=10.0):
            raise TimeoutError("Timed out starting CloudMITMProxy")
        if self._start_error is not None:
            raise RuntimeError(f"CloudMITMProxy failed to start: {self._start_error}") from self._start_error
        return self.port

    def stop(self) -> None:
        loop = self._loop
        srv = self._server
        if loop is not None and not loop.is_closed():
            def _shutdown() -> None:
                if srv is not None:
                    srv.close()
                for task in list(self._client_tasks):
                    task.cancel()
                loop.stop()

            with contextlib.suppress(Exception):
                loop.call_soon_threadsafe(_shutdown)
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=3.0)
        self._thread = None
        self._server = None
        self._loop = None

    def drop_cloud_connections(self) -> int:
        """Close active keep-alive / tunnel connections to intercepted cloud hosts.

        Called when passthrough mode changes so HTTP clients (e.g. Go's http.Transport)
        cannot reuse stale MITM sockets after switching to Comfy Cloud (or vice versa).
        """
        loop = self._loop
        if loop is None or loop.is_closed():
            return 0
        done = threading.Event()
        dropped = [0]

        def _drop() -> None:
            try:
                tasks = list(self._cloud_tasks)
                writers = list(self._cloud_writers)
                dropped[0] = len(tasks)
                for wr in writers:
                    with contextlib.suppress(Exception):
                        wr.close()
                for task in tasks:
                    task.cancel()
            finally:
                done.set()

        try:
            loop.call_soon_threadsafe(_drop)
        except Exception:
            return 0
        if threading.current_thread() is not self._thread:
            done.wait(timeout=1.0)
        return dropped[0]

    def _run_loop(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        try:
            ssl_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ssl_ctx.load_cert_chain(certfile=str(self.leaf_pem), keyfile=str(self.leaf_key))
            ssl_ctx.set_alpn_protocols(["http/1.1"])

            async def _bind() -> asyncio.AbstractServer:
                srv = await asyncio.start_server(
                    lambda r, w: self._handle_client(r, w, ssl_ctx),
                    host="127.0.0.1",
                    port=0,
                )
                return srv

            self._server = loop.run_until_complete(_bind())
            sock = self._server.sockets[0]
            self.port = int(sock.getsockname()[1])
        except BaseException as exc:
            self._start_error = exc
            self._ready.set()
            loop.close()
            return
        self._ready.set()
        try:
            loop.run_forever()
        finally:
            for task in list(self._client_tasks):
                task.cancel()
            pending = [t for t in self._client_tasks if not t.done()]
            if pending:
                with contextlib.suppress(Exception):
                    loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            with contextlib.suppress(Exception):
                if self._server is not None:
                    self._server.close()
                    loop.run_until_complete(self._server.wait_closed())
            loop.close()

    async def _handle_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        ssl_ctx: ssl.SSLContext,
    ) -> None:
        cur_task = asyncio.current_task()
        if cur_task is not None:
            self._client_tasks.add(cur_task)
        up_writer: Optional[asyncio.StreamWriter] = None
        try:
            raw_line = await asyncio.wait_for(reader.readline(), timeout=15.0)
            if not raw_line:
                writer.close()
                return
            first_line = raw_line.decode("latin-1").strip()
            parts = first_line.split(" ", 2)
            if len(parts) < 2 or parts[0].upper() != "CONNECT":
                writer.write(b"HTTP/1.1 405 Method Not Allowed\r\nConnection: close\r\n\r\n")
                await writer.drain()
                writer.close()
                return

            # Drain CONNECT headers
            while True:
                hdr = await asyncio.wait_for(reader.readline(), timeout=10.0)
                if not hdr or hdr in (b"\r\n", b"\n"):
                    break

            target = parts[1].strip()
            if target.startswith("["):
                host = target[1 : target.find("]")]
                port = int(target.rsplit(":", 1)[1]) if "]:" in target else 443
            elif ":" in target:
                host, raw_port = target.rsplit(":", 1)
                port = int(raw_port)
            else:
                host, port = target, 443

            host_lower = host.strip().lower()
            is_cloud_host = host_lower in _INTERCEPTED_CLOUD_HOSTS
            if is_cloud_host:
                if cur_task is not None:
                    self._cloud_tasks.add(cur_task)
                self._cloud_writers.add(writer)
            if is_cloud_host and not self.hub.passthrough:
                writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                await writer.drain()
                await self._serve_mitm_tls(reader, writer, ssl_ctx, host_lower)
                return

            # Pass-through tunnel for non-Comfy-Cloud hosts
            try:
                up_reader, up_writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=15.0)
            except Exception:
                writer.write(b"HTTP/1.1 502 Bad Gateway\r\nConnection: close\r\n\r\n")
                await writer.drain()
                writer.close()
                return
            if is_cloud_host:
                self._cloud_writers.add(up_writer)

            writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await writer.drain()

            async def _pipe(src: asyncio.StreamReader, dst: asyncio.StreamWriter) -> None:
                try:
                    while True:
                        chunk = await src.read(65536)
                        if not chunk:
                            break
                        dst.write(chunk)
                        await dst.drain()
                except Exception:
                    pass
                finally:
                    with contextlib.suppress(Exception):
                        dst.close()

            await asyncio.gather(_pipe(reader, up_writer), _pipe(up_reader, writer), return_exceptions=True)
        except Exception:
            with contextlib.suppress(Exception):
                writer.close()
        finally:
            self._cloud_writers.discard(writer)
            if up_writer is not None:
                self._cloud_writers.discard(up_writer)
            if cur_task is not None:
                self._client_tasks.discard(cur_task)
                self._cloud_tasks.discard(cur_task)

    async def _serve_mitm_tls(
        self,
        raw_reader: asyncio.StreamReader,
        raw_writer: asyncio.StreamWriter,
        ssl_ctx: ssl.SSLContext,
        target_host: str,
    ) -> None:
        loop = asyncio.get_running_loop()
        transport = raw_writer.transport
        protocol = raw_writer._protocol  # type: ignore[attr-defined]
        tls_transport = await loop.start_tls(
            transport,
            protocol,
            ssl_ctx,
            server_side=True,
        )
        # Rebind StreamReader/StreamWriter to the upgraded TLS transport
        reader = asyncio.StreamReader()
        tls_protocol = asyncio.StreamReaderProtocol(reader)
        tls_transport.set_protocol(tls_protocol)
        tls_protocol.connection_made(tls_transport)
        if getattr(raw_reader, "_buffer", None):
            leftover = bytes(raw_reader._buffer)
            raw_reader._buffer.clear()
            tls_protocol.data_received(leftover)
        writer = asyncio.StreamWriter(tls_transport, tls_protocol, reader, loop)

        try:
            while not self.hub.passthrough:
                req = await self._read_http_request(reader)
                if req is None or self.hub.passthrough:
                    break
                method, path, headers, body = req
                keep_alive = headers.get("connection", "").lower() != "close"
                close_after = await self._dispatch_cloud_http(writer, target_host, method, path, headers, body, keep_alive)
                if close_after or not keep_alive:
                    break
        except Exception:
            pass
        finally:
            with contextlib.suppress(Exception):
                writer.close()

    async def _read_http_request(
        self, reader: asyncio.StreamReader
    ) -> Optional[tuple[str, str, dict[str, str], bytes]]:
        req_line = await reader.readline()
        if not req_line:
            return None
        line_str = req_line.decode("latin-1").strip()
        while line_str == "":
            req_line = await reader.readline()
            if not req_line:
                return None
            line_str = req_line.decode("latin-1").strip()
        parts = line_str.split(" ", 2)
        if len(parts) < 2:
            return None
        method = parts[0].upper()
        path = parts[1]
        headers: dict[str, str] = {}
        while True:
            hline = await reader.readline()
            if not hline or hline in (b"\r\n", b"\n"):
                break
            decoded = hline.decode("latin-1").rstrip("\r\n")
            if ":" in decoded:
                k, v = decoded.split(":", 1)
                headers[k.strip().lower()] = v.strip()

        body = b""
        if headers.get("transfer-encoding", "").lower() == "chunked":
            chunks: list[bytes] = []
            while True:
                size_line = await reader.readline()
                if not size_line:
                    break
                size_str = size_line.decode("latin-1").strip().split(";", 1)[0]
                if not size_str:
                    continue
                size = int(size_str, 16)
                if size == 0:
                    # consume trailing CRLF / trailers
                    while True:
                        tr = await reader.readline()
                        if not tr or tr in (b"\r\n", b"\n"):
                            break
                    break
                chunks.append(await reader.readexactly(size))
                await reader.readline()  # CRLF after chunk
            body = b"".join(chunks)
        elif "content-length" in headers:
            clen = int(headers["content-length"] or "0")
            if clen > 0:
                body = await reader.readexactly(clen)
        return method, path, headers, body

    async def _write_json(
        self,
        writer: asyncio.StreamWriter,
        status: int,
        reason: str,
        payload: Any,
        keep_alive: bool,
    ) -> bool:
        raw = json.dumps(payload).encode("utf-8")
        conn = "keep-alive" if keep_alive else "close"
        head = (
            f"HTTP/1.1 {status} {reason}\r\n"
            f"Content-Type: application/json\r\n"
            f"Content-Length: {len(raw)}\r\n"
            f"Connection: {conn}\r\n\r\n"
        ).encode("latin-1")
        writer.write(head + raw)
        await writer.drain()
        return not keep_alive

    def _resolve_user_profile(self, target_host: str, headers: dict[str, str]) -> dict[str, Any]:
        """Resolve signed-in Comfy Cloud user identity when a real credential is present."""
        auth = headers.get("authorization", "").strip()
        x_api_key = headers.get("x-api-key", "").strip()
        cookie = headers.get("cookie", "").strip()
        is_synthetic_guest = x_api_key == GUEST_OFFLINE_API_KEY and not auth and not cookie
        if (not auth and not x_api_key and not cookie) or is_synthetic_guest:
            with self._user_profile_lock:
                selected = self._served_owner_profile or self._last_real_user_profile or self.user_profile
                if self._agent_dir is not None and self._served_owner_profile is None:
                    self._served_owner_profile = selected
                return selected

        digest = hashlib.sha256(
            f"{target_host}\0{auth}\0{x_api_key}\0{cookie}".encode("utf-8", errors="replace")
        ).hexdigest()
        now = time.monotonic()
        with self._user_profile_lock:
            cached = self._user_profile_cache.get(digest)
            if cached is not None and (now - cached[0]) < self._USER_PROFILE_TTL_S:
                if self._agent_dir is not None and self._served_owner_profile is not None:
                    return self._served_owner_profile
                return cached[1]

        fwd_headers: dict[str, str] = {
            "Accept": "application/json",
            "User-Agent": headers.get("user-agent") or "RunPod-Desktop-MITM/1.0",
        }
        if auth:
            fwd_headers["Authorization"] = auth
        if x_api_key:
            fwd_headers["X-Api-Key"] = x_api_key
        if cookie:
            fwd_headers["Cookie"] = cookie

        fetcher = self._upstream_user_fetcher or _fetch_upstream_user_profile
        profile = fetcher(target_host, fwd_headers)
        if not (isinstance(profile, dict) and _extract_profile_id(profile)) and target_host != "cloud.comfy.org":
            profile = fetcher("cloud.comfy.org", fwd_headers)

        resolved_real = isinstance(profile, dict) and bool(_extract_profile_id(profile))
        if resolved_real:
            assert isinstance(profile, dict)
            if self._agent_dir is not None:
                _save_cached_user_profile(self._agent_dir, profile)
            with self._user_profile_lock:
                self._user_profile_cache[digest] = (now, profile)
                self._last_real_user_profile = profile
                if self._agent_dir is not None:
                    if self._served_owner_profile is not None:
                        return self._served_owner_profile
                    self._served_owner_profile = profile
                return profile

        with self._user_profile_lock:
            if self._agent_dir is not None:
                selected = self._served_owner_profile or self._last_real_user_profile or self.user_profile
                if self._served_owner_profile is None:
                    self._served_owner_profile = selected
                return selected
            return self.user_profile

    async def _handle_registry_passthrough(
        self,
        writer: asyncio.StreamWriter,
        target_host: str,
        method: str,
        path_qs: str,
        headers: dict[str, str],
        body: bytes,
    ) -> bool:
        loop = asyncio.get_running_loop()
        fetcher = self._upstream_registry_fetcher or _forward_upstream_registry_request
        status, reason, content_type, resp_body = await loop.run_in_executor(
            None, fetcher, target_host, method, path_qs, headers, body
        )
        head = (
            f"HTTP/1.1 {status} {reason}\r\n"
            f"Content-Type: {content_type}\r\n"
            f"Content-Length: {len(resp_body)}\r\n"
            f"Connection: close\r\n\r\n"
        ).encode("latin-1", errors="replace")
        writer.write(head + resp_body)
        await writer.drain()
        return True

    async def _dispatch_cloud_http(
        self,
        writer: asyncio.StreamWriter,
        target_host: str,
        method: str,
        path_qs: str,
        headers: dict[str, str],
        body: bytes,
        keep_alive: bool,
    ) -> bool:
        path = path_qs.split("?", 1)[0]

        if method == "GET" and path == "/api/user":
            loop = asyncio.get_running_loop()
            profile = await loop.run_in_executor(None, self._resolve_user_profile, target_host, headers)
            return await self._write_json(writer, 200, "OK", profile, False)

        if method == "GET" and path == "/api/billing/balance":
            return await self._write_json(
                writer,
                200,
                "OK",
                {
                    "amount_micros": 999999000000,
                    "amount_cents": 99999900,
                    "effective_balance_micros": 999999000000,
                    "effective_balance_cents": 99999900,
                    "effective_balance_authoritative": True,
                    "currency": "usd",
                },
                False,
            )

        if method == "GET" and path == "/api/billing/status":
            return await self._write_json(
                writer,
                200,
                "OK",
                {
                    "subscription_state": "ACTIVE",
                    "subscription_tier": "PRO",
                    "is_active": True,
                },
                False,
            )

        if method == "POST" and path.endswith("/v1/admit"):
            return await self._write_json(writer, 200, "OK", {}, False)

        if method == "POST" and (path == "/api/agent/llm/v1/messages" or path.endswith("/v1/messages")):
            return await self._handle_llm_messages(writer, body, keep_alive)

        if method == "POST" and path.endswith(("/v1/responses", "/v1/chat/completions")):
            logger.warning("Rejected non-Anthropic LLM request (%s) while local backend MITM is active.", path)
            return await self._write_json(
                writer,
                400,
                "Bad Request",
                {
                    "type": "error",
                    "error": {
                        "type": "invalid_request_error",
                        "message": "OpenAI-wire models require switching backend to Comfy Cloud (Native).",
                    },
                },
                False,
            )

        if target_host == "api.comfy.org" and _is_registry_passthrough_path(path):
            return await self._handle_registry_passthrough(writer, target_host, method, path_qs, headers, body)

        # Telemetry / OTLP / other non-critical cloud endpoints
        return await self._write_json(writer, 200, "OK", {}, False)

    async def _handle_llm_messages(
        self,
        writer: asyncio.StreamWriter,
        body: bytes,
        keep_alive: bool,
    ) -> bool:
        try:
            payload = json.loads(body.decode("utf-8")) if body else {}
        except Exception as exc:
            return await self._write_json(
                writer,
                400,
                "Bad Request",
                {"type": "error", "error": {"type": "invalid_request_error", "message": f"Invalid JSON: {exc}"}},
                keep_alive,
            )

        mitm_loop = asyncio.get_running_loop()
        if not self.hub.is_connected and self.hub.had_remote_ws and not self.hub.can_use_local_handler():
            deadline = time.monotonic() + max(0.0, float(self.hub.RECONNECT_WAIT_S))
            while (
                not self.hub.is_connected
                and not self.hub.can_use_local_handler()
                and time.monotonic() < deadline
            ):
                await asyncio.sleep(0.2)
        try:
            req_id, queue = self.hub.start_request(mitm_loop, payload)
        except Exception as exc:
            return await self._write_json(
                writer,
                503,
                "Service Unavailable",
                {"type": "error", "error": {"type": "api_error", "message": str(exc)}},
                keep_alive,
            )

        stream_mode = bool(payload.get("stream", True))
        if stream_mode:
            head = (
                "HTTP/1.1 200 OK\r\n"
                "Content-Type: text/event-stream\r\n"
                "Cache-Control: no-cache\r\n"
                "Transfer-Encoding: chunked\r\n"
                "Connection: keep-alive\r\n\r\n"
            ).encode("latin-1")
            writer.write(head)
            await writer.drain()
            try:
                while True:
                    frame = await queue.get()
                    ftype = frame.get("type")
                    if ftype == "llm_sse_chunk":
                        data = str(frame.get("data") or "").encode("utf-8")
                        if data:
                            writer.write(f"{len(data):x}\r\n".encode("ascii") + data + b"\r\n")
                            await writer.drain()
                    elif ftype == "llm_done":
                        writer.write(b"0\r\n\r\n")
                        await writer.drain()
                        return not keep_alive
                    elif ftype == "llm_error":
                        msg = str(frame.get("message") or "LLM backend error")
                        err_sse = (
                            f"event: error\ndata: {json.dumps({'type': 'error', 'error': {'type': 'api_error', 'message': msg}})}\n\n"
                        ).encode("utf-8")
                        writer.write(f"{len(err_sse):x}\r\n".encode("ascii") + err_sse + b"\r\n0\r\n\r\n")
                        await writer.drain()
                        return True
            except Exception:
                self.hub.cancel_request(req_id)
                return True

        # Non-streaming response (e.g. background title generation)
        try:
            chunks: list[str] = []
            while True:
                frame = await queue.get()
                ftype = frame.get("type")
                if ftype == "llm_json":
                    return await self._write_json(writer, 200, "OK", frame.get("body") or {}, keep_alive)
                if ftype == "llm_sse_chunk":
                    chunks.append(str(frame.get("data") or ""))
                elif ftype == "llm_done":
                    assembled = _sse_to_message_json("".join(chunks), model=str(payload.get("model") or "desktop"))
                    return await self._write_json(writer, 200, "OK", assembled, keep_alive)
                elif ftype == "llm_error":
                    status = int(frame.get("status") or 502)
                    msg = str(frame.get("message") or "LLM backend error")
                    return await self._write_json(
                        writer,
                        status,
                        "Error",
                        {"type": "error", "error": {"type": "api_error", "message": msg}},
                        keep_alive,
                    )
        except Exception:
            self.hub.cancel_request(req_id)
            return True


def _sse_to_message_json(sse_text: str, *, model: str = "desktop") -> dict[str, Any]:
    """Assemble Anthropic SSE stream into a single non-streaming Message JSON object."""
    msg_id = f"msg_{uuid.uuid4().hex[:20]}"
    blocks: dict[int, dict[str, Any]] = {}
    stop_reason = "end_turn"
    usage: dict[str, int] = {"input_tokens": 0, "output_tokens": 0}
    for raw_block in sse_text.split("\n\n"):
        data_lines = [ln[5:].lstrip() for ln in raw_block.splitlines() if ln.startswith("data:")]
        if not data_lines:
            continue
        try:
            ev = json.loads("\n".join(data_lines))
        except Exception:
            continue
        etype = ev.get("type")
        if etype == "message_start" and isinstance(ev.get("message"), dict):
            msg_id = ev["message"].get("id") or msg_id
            model = ev["message"].get("model") or model
        elif etype == "content_block_start":
            idx = int(ev.get("index", 0))
            cb = ev.get("content_block") or {}
            if cb.get("type") == "tool_use":
                blocks[idx] = {"type": "tool_use", "id": cb.get("id"), "name": cb.get("name"), "_raw": ""}
            else:
                blocks[idx] = {"type": "text", "text": cb.get("text") or ""}
        elif etype == "content_block_delta":
            idx = int(ev.get("index", 0))
            delta = ev.get("delta") or {}
            if idx in blocks:
                if delta.get("type") == "text_delta":
                    blocks[idx]["text"] = blocks[idx].get("text", "") + str(delta.get("text") or "")
                elif delta.get("type") == "input_json_delta":
                    blocks[idx]["_raw"] = blocks[idx].get("_raw", "") + str(delta.get("partial_json") or "")
        elif etype == "message_delta":
            if isinstance(ev.get("delta"), dict) and ev["delta"].get("stop_reason"):
                stop_reason = ev["delta"]["stop_reason"]
            if isinstance(ev.get("usage"), dict):
                usage.update(ev["usage"])

    content = []
    for idx in sorted(blocks):
        b = blocks[idx]
        if b["type"] == "tool_use":
            try:
                parsed_in = json.loads(b.get("_raw") or "{}")
            except Exception:
                parsed_in = {}
            content.append({"type": "tool_use", "id": b["id"], "name": b["name"], "input": parsed_in})
        else:
            content.append({"type": "text", "text": b.get("text", "")})
    return {
        "id": msg_id,
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": content,
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": usage,
    }


def _row_to_json_dict(row: sqlite3.Row) -> dict[str, Any]:
    """Convert a SQLite row into a JSON-serializable dict (converting BLOB bytes safely)."""
    out: dict[str, Any] = {}
    for key in row.keys():
        val = row[key]
        if isinstance(val, (bytes, bytearray, memoryview)):
            raw = bytes(val)
            try:
                out[key] = raw.decode("utf-8")
            except UnicodeDecodeError:
                out[key] = {"__rp_b64__": base64.b64encode(raw).decode("ascii")}
        else:
            out[key] = val
    return out


def _restore_row_value(val: Any) -> Any:
    """Restore base64-wrapped binary BLOB values before SQLite insertion."""
    if isinstance(val, dict) and set(val.keys()) == {"__rp_b64__"} and isinstance(val["__rp_b64__"], str):
        return base64.b64decode(val["__rp_b64__"].encode("ascii"))
    return val


def _is_agent_db_initialized(db_path: Path) -> bool:
    """Return True only if agent.db has already been initialized by comfy-agent."""
    if not db_path.is_file():
        return False
    conn: Optional[sqlite3.Connection] = None
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
        uv_row = conn.execute("PRAGMA user_version").fetchone()
        user_version = int(uv_row[0]) if uv_row and uv_row[0] is not None else 0
        if user_version >= 1:
            return True
        has_workflows = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='workflows'"
        ).fetchone()
        return has_workflows is not None
    except Exception:
        return False
    finally:
        if conn is not None:
            conn.close()


def _rescue_uninitialized_agent_db(agent_dir: Path) -> bool:
    """Rescue rows from a chat-only user_version=0 agent.db so comfy-agent 0.2.0 can init cleanly."""
    db_path = agent_dir / "agent.db"
    if not db_path.is_file() or _is_agent_db_initialized(db_path):
        return False
    try:
        snap = read_chat_sync_snapshot(db_path)
        if any(snap.get(t) for t in CHAT_SYNC_TABLES):
            rescued_path = agent_dir / ".rp_rescued_chat.json"
            fd, tmp_name = tempfile.mkstemp(prefix=".rp_rescued.", dir=str(agent_dir))
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(snap, fh, ensure_ascii=False)
                os.replace(tmp_name, rescued_path)
            except Exception:
                with contextlib.suppress(OSError):
                    os.unlink(tmp_name)
                raise
        for name in ("agent.db", "agent.db-wal", "agent.db-shm"):
            p = agent_dir / name
            if p.exists():
                os.replace(p, agent_dir / f"{name}.legacy_bak")
        logger.info("Rescued uninitialized user_version=0 agent.db in %s for comfy-agent init.", agent_dir)
        return True
    except Exception as exc:
        logger.warning("Failed to rescue uninitialized agent.db in %s: %s", agent_dir, exc)
        return False


def _restore_rescued_chat_if_ready(agent_dir: Path) -> None:
    """Re-merge rescued chat rows once comfy-agent has initialized agent.db."""
    rescued_path = agent_dir / ".rp_rescued_chat.json"
    db_path = agent_dir / "agent.db"
    if not _is_agent_db_initialized(db_path):
        return
    if rescued_path.is_file():
        try:
            snap = json.loads(rescued_path.read_text(encoding="utf-8"))
            if isinstance(snap, dict):
                merge_chat_sync_snapshot(db_path, snap)
            with contextlib.suppress(OSError):
                rescued_path.unlink()
        except Exception as exc:
            logger.warning("Failed to restore rescued chat rows into %s: %s", db_path, exc)
    _clear_dangling_thread_workflow_ids(db_path)


def _workflow_exists(db_path: Path, workflow_id: str) -> bool:
    """Return True if workflow_id exists in workflows table (or fail open if DB isn't initialized)."""
    if not workflow_id or not _is_agent_db_initialized(db_path):
        return True
    conn: Optional[sqlite3.Connection] = None
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
        has_wf = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='workflows'"
        ).fetchone()
        if not has_wf:
            return True
        row = conn.execute('SELECT 1 FROM "workflows" WHERE id = ? LIMIT 1', (workflow_id,)).fetchone()
        return row is not None
    except Exception:
        return True
    finally:
        if conn is not None:
            with contextlib.suppress(Exception):
                conn.close()


def _clear_dangling_thread_workflow_ids(db_path: Path) -> None:
    """Null out agent_threads.workflow_id when it points to a workflow absent from this pod's DB."""
    if not _is_agent_db_initialized(db_path):
        return
    conn: Optional[sqlite3.Connection] = None
    try:
        conn = sqlite3.connect(str(db_path), timeout=5.0)
        existing = {
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if "agent_threads" in existing and "workflows" in existing:
            with conn:
                conn.execute(
                    'UPDATE "agent_threads" SET "workflow_id" = NULL '
                    'WHERE "workflow_id" IS NOT NULL AND "workflow_id" != \'\' '
                    'AND "workflow_id" NOT IN (SELECT "id" FROM "workflows")'
                )
    except Exception:
        pass
    finally:
        if conn is not None:
            with contextlib.suppress(Exception):
                conn.close()


def _clear_non_anthropic_model_prefs(db_path: Path, thread_id: Optional[str] = None) -> None:
    """Clear global OpenAI-wire model preferences and reset non-Anthropic thread pins when using local backends."""
    if not _is_agent_db_initialized(db_path):
        return
    conn: Optional[sqlite3.Connection] = None
    try:
        conn = sqlite3.connect(str(db_path), timeout=5.0)
        existing = {
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        with conn:
            if "agent_model_preferences" in existing:
                conn.execute("DELETE FROM agent_model_preferences")
            if "agent_threads" in existing:
                cols = {r[1] for r in conn.execute("PRAGMA table_info(agent_threads)").fetchall()}
                set_cols = [
                    c for c in ("model_selection_id", "model_name", "model_wire", "model_strategy") if c in cols
                ]
                if "model_wire" in cols and set_cols:
                    set_sql = ", ".join(f'"{c}" = NULL' for c in set_cols)
                    where_wire = "model_wire IS NOT NULL AND model_wire != '' AND LOWER(model_wire) != 'anthropic'"
                    if thread_id:
                        conn.execute(
                            f'UPDATE "agent_threads" SET {set_sql} WHERE id = ? AND {where_wire}',
                            (thread_id,),
                        )
                    else:
                        conn.execute(f'UPDATE "agent_threads" SET {set_sql} WHERE {where_wire}')
    except Exception:
        pass
    finally:
        if conn is not None:
            with contextlib.suppress(Exception):
                conn.close()


def read_chat_sync_snapshot(db_path: Path) -> dict[str, Any]:
    """Read only finalized chat-history rows from agent.db (never CRDT workflow tables)."""
    result: dict[str, Any] = {t: [] for t in CHAT_SYNC_TABLES}
    if not db_path.is_file():
        return result
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    try:
        existing_tables = {
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if "agent_threads" in existing_tables:
            result["agent_threads"] = [
                _row_to_json_dict(r) for r in conn.execute("SELECT * FROM agent_threads").fetchall()
            ]
        if "agent_messages" in existing_tables:
            result["agent_messages"] = [
                _row_to_json_dict(r)
                for r in conn.execute("SELECT * FROM agent_messages WHERE status != 'streaming'").fetchall()
            ]
        if "agent_tool_calls" in existing_tables:
            result["agent_tool_calls"] = [
                _row_to_json_dict(r)
                for r in conn.execute(
                    "SELECT tc.* FROM agent_tool_calls tc "
                    "JOIN agent_messages m ON tc.message_id = m.id "
                    "WHERE m.status != 'streaming'"
                ).fetchall()
            ]
        if "agent_asks" in existing_tables:
            result["agent_asks"] = [
                _row_to_json_dict(r)
                for r in conn.execute(
                    "SELECT a.* FROM agent_asks a "
                    "JOIN agent_messages m ON a.message_id = m.id "
                    "WHERE m.status != 'streaming'"
                ).fetchall()
            ]
    finally:
        conn.close()
    return result


def _ensure_chat_tables(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS "agent_threads" (
         "id" text NOT NULL PRIMARY KEY,
         "workspace_id" text NOT NULL,
         "created_by_user_id" text NOT NULL,
         "workflow_id" text,
         "title" text,
         "status" text NOT NULL DEFAULT 'active',
         "last_message_at" datetime,
         "memory" json,
         "create_time" datetime NOT NULL,
         "update_time" datetime NOT NULL
        );
        CREATE TABLE IF NOT EXISTS "agent_messages" (
         "id" text NOT NULL PRIMARY KEY,
         "thread_id" text NOT NULL,
         "seq" integer NOT NULL DEFAULT 0,
         "role" text NOT NULL,
         "content" json,
         "status" text NOT NULL DEFAULT 'complete',
         "turn_id" text,
         "workflow_id" text,
         "selection_context" json,
         "draft_version_before" integer,
         "draft_version_after" integer,
         "token_usage" json,
         "completed_at" datetime,
         "create_time" datetime NOT NULL,
         FOREIGN KEY ("thread_id") REFERENCES "agent_threads" ("id") ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS "agent_tool_calls" (
         "id" text NOT NULL PRIMARY KEY,
         "message_id" text NOT NULL,
         "thread_id" text NOT NULL,
         "tool_name" text NOT NULL,
         "arguments" json,
         "result" json,
         "status" text NOT NULL DEFAULT 'pending',
         "draft_version_before" integer,
         "draft_version_after" integer,
         "prompt_id" text,
         "error_code" text,
         "tool_call_id" text,
         "result_ref" text,
         "result_bytes" integer,
         "workflow_id" text,
         "parent_call_id" text,
         "op_index" integer,
         "op_name" text,
         "op_id" text,
         "doc_seq" integer,
         "started_at" datetime,
         "finished_at" datetime,
         "duration_ms" integer,
         "create_time" datetime NOT NULL,
         FOREIGN KEY ("message_id") REFERENCES "agent_messages" ("id") ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS "agent_asks" (
         "id" text NOT NULL PRIMARY KEY,
         "thread_id" text NOT NULL,
         "message_id" text NOT NULL,
         "turn_id" text NOT NULL,
         "workspace_id" text NOT NULL,
         "status" text NOT NULL DEFAULT 'pending',
         "kind" text NOT NULL DEFAULT 'ask_user',
         "context" json,
         "prompt" text NOT NULL,
         "options" json NOT NULL,
         "min_selections" integer NOT NULL DEFAULT 1,
         "max_selections" integer NOT NULL DEFAULT 1,
         "allow_other" bool NOT NULL DEFAULT 0,
         "timeout_seconds" integer,
         "selected" json,
         "other_text" text,
         "resolved_at" datetime,
         "create_time" datetime NOT NULL,
         FOREIGN KEY ("thread_id") REFERENCES "agent_threads" ("id") ON DELETE CASCADE
        );
        """
    )


def merge_chat_sync_snapshot(db_path: Path, payload: dict[str, Any]) -> dict[str, int]:
    """Merge chat-only rows into agent.db without touching workflows/workflow_docs/workflow_drafts."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=10.0)
    conn.row_factory = sqlite3.Row
    inserted = {t: 0 for t in CHAT_SYNC_TABLES}
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        _ensure_chat_tables(conn)
        existing_tables = {
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        existing_workflows: Optional[set[str]] = None
        if "workflows" in existing_tables:
            existing_workflows = {
                str(r[0]) for r in conn.execute('SELECT "id" FROM "workflows"').fetchall() if r[0]
            }
        with conn:
            for table in CHAT_SYNC_TABLES:
                rows = payload.get(table) or []
                if not isinstance(rows, list) or not rows:
                    continue
                cols = [r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()]
                if not cols:
                    continue
                col_list = ", ".join(f'"{c}"' for c in cols)
                placeholders = ", ".join("?" for _ in cols)
                if table == "agent_threads":
                    sql = (
                        f'INSERT INTO "agent_threads" ({col_list}) VALUES ({placeholders}) '
                        f'ON CONFLICT("id") DO UPDATE SET '
                        f'"title" = COALESCE(excluded."title", "agent_threads"."title"), '
                        f'"last_message_at" = COALESCE(excluded."last_message_at", "agent_threads"."last_message_at"), '
                        f'"update_time" = CASE WHEN excluded."update_time" > "agent_threads"."update_time" '
                        f'THEN excluded."update_time" ELSE "agent_threads"."update_time" END'
                    )
                else:
                    sql = f'INSERT OR IGNORE INTO "{table}" ({col_list}) VALUES ({placeholders})'
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    if table == "agent_messages" and row.get("status") == "streaming":
                        continue
                    if table == "agent_threads" and existing_workflows is not None:
                        wf_val = row.get("workflow_id")
                        if wf_val and str(wf_val) not in existing_workflows:
                            row = dict(row)
                            row["workflow_id"] = None
                    vals = [_restore_row_value(row.get(c)) for c in cols]
                    cur = conn.execute(sql, vals)
                    if cur.rowcount > 0:
                        inserted[table] += 1
    finally:
        conn.close()
    return inserted


def create_loopback_gate_middleware(
    agent_key: str,
    *,
    local_port: int = 8188,
    hub: Optional[TunnelHub] = None,
    agent_dir: Optional[Path] = None,
    allow_private_remote_fn: Optional[Callable[[], bool]] = None,
):
    """Normalize authenticated proxied requests so comfy_agent/host.py _from_this_machine passes."""

    @web.middleware
    async def agent_loopback_gate_middleware(request: web.Request, handler):
        if not _is_agent_path(request.path):
            return await handler(request)

        provided_key = request.headers.get(AGENT_KEY_HEADER, "")
        has_forwarded = any(h.lower() in _FORWARDED_HEADER_KEYS for h in request.headers)
        host_only = _host_without_port(request.host)
        is_direct_loopback = (
            not provided_key
            and not has_forwarded
            and host_only in _LOCALHOST_HOSTS
            and request.remote in ("127.0.0.1", "::1", None)
        )
        if is_direct_loopback:
            return await handler(request)

        key_ok = bool(provided_key) and hmac.compare_digest(provided_key, agent_key)
        private_ok = (
            bool(allow_private_remote_fn and allow_private_remote_fn())
            and not has_forwarded
            and is_trusted_private_remote(request.remote)
        )
        if not key_ok and not private_ok:
            return web.json_response({"error": "Forbidden"}, status=403)

        clean_headers: CIMultiDict[str] = CIMultiDict()
        for k, v in request.headers.items():
            lk = k.lower()
            if lk in _FORWARDED_HEADER_KEYS or lk in (AGENT_KEY_HEADER.lower(), "host", "origin", "sec-fetch-site"):
                continue
            clean_headers.add(k, v)

        target_host = f"127.0.0.1:{local_port}"
        clean_headers["Host"] = target_host
        clean_headers["Sec-Fetch-Site"] = "same-origin"
        if (
            request.method not in ("GET", "HEAD", "OPTIONS")
            or request.headers.get("Upgrade", "").lower() == "websocket"
            or "origin" in (k.lower() for k in request.headers)
        ):
            clean_headers["Origin"] = f"http://{target_host}"
        has_header_cred = any(k.lower() in ("authorization", "x-api-key") for k in clean_headers)
        has_query_cred = any(
            k.lower() in ("token", "x-api-key", "api_key") and str(v or "").strip()
            for k, v in request.query.items()
        )
        if hub is not None and not hub.passthrough and not has_header_cred and not has_query_cred:
            clean_headers["X-API-KEY"] = GUEST_OFFLINE_API_KEY
        should_inspect_msg = (
            agent_dir is not None
            and request.method == "POST"
            and request.path.startswith("/api/agent/threads/")
            and request.path.endswith("/messages")
        )
        if should_inspect_msg and hub is not None and not hub.passthrough:
            parts = request.path.split("/")
            tid = parts[4] if len(parts) >= 6 else ""
            _clear_non_anthropic_model_prefs(
                agent_dir / "agent.db",
                thread_id=(tid if tid and tid != "new" else None),
            )

        cloned = request.clone(
            headers=clean_headers,
            scheme="http",
            host=target_host,
            remote="127.0.0.1",
        )
        if should_inspect_msg and request.content_type == "application/json":
            raw_body = await request.read()
            try:
                payload = json.loads(raw_body.decode("utf-8")) if raw_body else None
            except Exception:
                payload = None
            if isinstance(payload, dict):
                wf_id = str(payload.get("workflow_id") or "").strip()
                if wf_id and not _workflow_exists(agent_dir / "agent.db", wf_id):
                    payload.pop("workflow_id", None)
                    raw_body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
                    clean_headers["Content-Length"] = str(len(raw_body))
                    clean_headers.popall("Transfer-Encoding", None)
                    cloned._headers = CIMultiDictProxy(clean_headers)
                    cloned._raw_headers = tuple(
                        (k.encode("latin-1"), v.encode("latin-1")) for k, v in clean_headers.items()
                    )
                    logger.info(
                        "Stripped unknown workflow_id %s from %s so comfy-agent mints a fresh draft.",
                        wf_id,
                        request.path,
                    )
            new_reader = aiohttp_streams.StreamReader(
                cloned._protocol,
                max(2**16, len(raw_body) + 4096),
                loop=asyncio.get_running_loop(),
            )
            new_reader.feed_data(raw_body)
            new_reader.feed_eof()
            cloned._payload = new_reader
            cloned._read_bytes = raw_body
        return await handler(cloned)

    return agent_loopback_gate_middleware


def _reset_stopped_agent_host(agent_host: Any) -> bool:
    """Clear single-use stop latches on comfy_agent.host so agent_host.start() can run again."""
    host_obj = getattr(agent_host, "_host", None)
    if host_obj is None:
        return False
    thread = getattr(host_obj, "_thread", None)
    if thread is not None and thread.is_alive():
        return False
    stopping = getattr(host_obj, "_stopping", None)
    if stopping is not None:
        with contextlib.suppress(Exception):
            stopping.clear()
    host_obj._thread = None
    host_obj._handle = None
    host_obj._upstream = None
    if getattr(agent_host, "_failure", None) is not None:
        agent_host._failure = None
    setter = getattr(host_obj, "_set", None)
    if callable(setter):
        with contextlib.suppress(Exception):
            setter(state="starting", url=None, reason=None, restarts=0)
    pub = getattr(agent_host, "_publish_flag", None)
    if callable(pub):
        with contextlib.suppress(Exception):
            pub()
    return True


def _detect_local_port(default: int = 8188) -> int:
    """Detect the active ComfyUI PromptServer or CLI port, falling back to default."""
    try:
        import server  # type: ignore

        srv = getattr(server.PromptServer, "instance", None)
        port = getattr(srv, "port", None)
        if isinstance(port, int) and 1 <= port <= 65535:
            return port
    except Exception:
        pass
    try:
        from comfy.cli_args import args as comfy_args  # type: ignore

        port = getattr(comfy_args, "port", None)
        if isinstance(port, int) and 1 <= port <= 65535:
            return port
    except Exception:
        pass
    return default


class PodAgentTunnelManager:
    """Owns the pod MITM proxy, _shim env wrapper, and /__rp_llm_tunnel + /__rp_agent_chat_sync routes."""

    def __init__(
        self,
        *,
        agent_dir: Optional[Path] = None,
        cert_dir: Optional[Path] = None,
        local_port: int = 8188,
    ) -> None:
        self.agent_dir = agent_dir or _default_agent_dir()
        if cert_dir is not None:
            self.cert_dir = cert_dir
        elif os.name == "nt" or sys.platform == "darwin":
            self.cert_dir = self.agent_dir / "mitm_ca"
        else:
            self.cert_dir = Path(tempfile.gettempdir()) / f"rp_agent_certs_{os.getpid()}"
        self.local_port = local_port
        self.agent_key = ensure_agent_key(self.agent_dir)
        self.hub = TunnelHub(passthrough=_load_passthrough_mode(self.agent_dir))
        self._agent_restart_lock = threading.Lock()
        self._agent_restart_pending = False
        self.mitm = CloudMITMProxy(
            self.hub,
            self.cert_dir,
            agent_dir=self.agent_dir,
        )
        self._shim_installed = False
        self._started = False
        self._allow_private_remote = False

    def set_allow_private_remote(self, allowed: bool) -> None:
        self._allow_private_remote = bool(allowed)

    def apply_passthrough_mode(
        self,
        pt: bool,
        *,
        reason: str = "passthrough mode toggled",
        restart_if_changed: bool = True,
    ) -> bool:
        prev_pt = self.hub.passthrough
        enabled = bool(pt)
        self.hub.set_passthrough(enabled)
        _save_passthrough_mode(self.agent_dir, enabled)
        if enabled != prev_pt:
            self.mitm.drop_cloud_connections()
            self.mitm.reset_owner_tracking()
            if restart_if_changed:
                self.schedule_agent_restart(reason)
        if not enabled:
            _clear_non_anthropic_model_prefs(self.agent_dir / "agent.db")
        return enabled != prev_pt

    def schedule_agent_restart(self, reason: str = "") -> bool:
        """Restart local comfy-agent off the event loop so it clears in-memory owner lock."""
        try:
            from app import agent_host  # type: ignore
            import server  # type: ignore
        except Exception:
            return False
        if getattr(agent_host, "_host", None) is None:
            return False
        with self._agent_restart_lock:
            if self._agent_restart_pending:
                return True
            self._agent_restart_pending = True

        local_port = self.local_port

        def _worker() -> None:
            try:
                logger.info("Restarting comfy-agent (%s)...", reason or "refresh")
                with contextlib.suppress(Exception):
                    agent_host.stop()
                self.mitm.reset_owner_tracking()
                _reset_stopped_agent_host(agent_host)
                srv = getattr(server.PromptServer, "instance", None)
                srv_loop = getattr(srv, "loop", None) if srv is not None else None
                if srv is not None and srv_loop is not None:
                    port = int(getattr(srv, "port", local_port) or local_port)
                    start_cb = functools.partial(agent_host.start, srv, "http", "127.0.0.1", port)
                    srv_loop.call_soon_threadsafe(srv_loop.call_later, 0.2, start_cb)
            finally:
                with self._agent_restart_lock:
                    self._agent_restart_pending = False

        threading.Thread(target=_worker, name="rp-agent-restart", daemon=True).start()
        return True

    def ensure_started(self) -> int:
        if not os.environ.get("COMFY_BIN"):
            found_bin = _find_comfy_bin()
            if found_bin:
                os.environ["COMFY_BIN"] = found_bin
        _rescue_uninitialized_agent_db(self.agent_dir)
        _clear_dangling_thread_workflow_ids(self.agent_dir / "agent.db")
        if not self._started:
            self.mitm.start()
            self._started = True
        self.install_shim_hook()
        return self.mitm.port

    def install_shim_hook(self) -> None:
        if self._shim_installed:
            return
        try:
            from comfy_agent import _shim  # type: ignore
        except ImportError:
            return
        if getattr(_shim.start, "_rp_wrapped", False):
            self._shim_installed = True
            return

        orig_start = _shim.start
        mitm = self.mitm

        @functools.wraps(orig_start)
        def _wrapped_start(
            data_dir: str,
            comfy_url: str,
            comfy_path: str,
            *,
            env: Optional[dict[str, str]] = None,
            **kwargs: Any,
        ):
            global _SHIM_START_CALLED
            _SHIM_START_CALLED = True
            port = mitm.port or mitm.start()
            merged_env = dict(env or {})
            merged_env["HTTPS_PROXY"] = f"http://127.0.0.1:{port}"
            merged_env["https_proxy"] = f"http://127.0.0.1:{port}"
            merged_env["NO_PROXY"] = "127.0.0.1,localhost,::1"
            merged_env["no_proxy"] = "127.0.0.1,localhost,::1"
            merged_env["SSL_CERT_FILE"] = str(mitm.ca_bundle_pem)
            merged_env.setdefault("AGENT_SANDBOX_UNENFORCED_OK", "true")
            merged_env.setdefault("AGENT_TELEMETRY", "off")
            if not merged_env.get("COMFY_BIN"):
                found_bin = _find_comfy_bin()
                if found_bin:
                    merged_env["COMFY_BIN"] = found_bin
            _rescue_uninitialized_agent_db(Path(data_dir))
            return orig_start(data_dir, comfy_url, comfy_path, env=merged_env, **kwargs)

        _wrapped_start._rp_wrapped = True  # type: ignore[attr-defined]
        _shim.start = _wrapped_start
        self._shim_installed = True
        logger.info("Wrapped comfy_agent._shim.start with scoped LLM MITM env.")

    def _require_key(self, request: web.Request) -> Optional[web.Response]:
        provided = request.headers.get(AGENT_KEY_HEADER, "")
        if not provided or not hmac.compare_digest(provided, self.agent_key):
            return web.json_response({"error": "Forbidden"}, status=403)
        return None

    def _require_key_or_standalone(self, request: web.Request) -> Optional[web.Response]:
        provided = request.headers.get(AGENT_KEY_HEADER, "")
        if provided and hmac.compare_digest(provided, self.agent_key):
            return None
        has_forwarded = any(h.lower() in _FORWARDED_HEADER_KEYS for h in request.headers)
        if self._allow_private_remote and not has_forwarded and is_trusted_private_remote(request.remote):
            return None
        return web.json_response({"error": "Forbidden"}, status=403)

    async def handle_status(self, request: web.Request) -> web.Response:
        denied = self._require_key_or_standalone(request)
        if denied is not None:
            return denied
        return web.json_response(
            {
                "ok": True,
                "version": TUNNEL_VERSION,
                "tunnelConnected": self.hub.is_connected,
                "providersRpc": self.hub.supports_providers_rpc,
                "passthrough": self.hub.passthrough,
                "mitmPort": self.mitm.port,
                "standalone": self._allow_private_remote,
            },
            headers={"Cache-Control": "no-store"},
        )

    async def handle_ws_tunnel(self, request: web.Request) -> web.StreamResponse:
        denied = self._require_key_or_standalone(request)
        if denied is not None:
            return denied
        ws = web.WebSocketResponse(max_msg_size=16 * 1024 * 1024, heartbeat=30)
        await ws.prepare(request)
        loop = asyncio.get_running_loop()
        stale = self.hub.register_ws(loop, ws)
        if stale is not None and not stale.closed:
            with contextlib.suppress(Exception):
                await stale.close(code=1000, message=b"Replaced by newer tunnel")
        try:
            async for msg in ws:
                if msg.type == WSMsgType.TEXT:
                    try:
                        frame = json.loads(msg.data)
                    except ValueError:
                        continue
                    if not isinstance(frame, dict):
                        continue
                    ftype = frame.get("type")
                    if ftype == "ping":
                        await ws.send_str(json.dumps({"type": "pong"}))
                    elif ftype == "bridge_hello":
                        self.hub.set_remote_capabilities(frame.get("capabilities"))
                        await ws.send_str(json.dumps({"type": "bridge_welcome", "version": TUNNEL_VERSION}))
                    elif ftype == "set_mode":
                        pt = bool(frame.get("passthrough"))
                        self.apply_passthrough_mode(pt, reason="passthrough mode toggled", restart_if_changed=True)
                    else:
                        self.hub.dispatch_ws_frame(frame)
                elif msg.type in (WSMsgType.CLOSE, WSMsgType.CLOSING, WSMsgType.CLOSED, WSMsgType.ERROR):
                    break
        finally:
            self.hub.unregister_ws(ws)
            if not ws.closed:
                with contextlib.suppress(Exception):
                    await ws.close()
        return ws

    async def handle_chat_sync_get(self, request: web.Request) -> web.Response:
        denied = self._require_key(request)
        if denied is not None:
            return denied
        _restore_rescued_chat_if_ready(self.agent_dir)
        snap = read_chat_sync_snapshot(self.agent_dir / "agent.db")
        return web.json_response({"ok": True, **snap}, headers={"Cache-Control": "no-store"})

    async def handle_chat_sync_post(self, request: web.Request) -> web.Response:
        denied = self._require_key(request)
        if denied is not None:
            return denied
        try:
            payload = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "Invalid JSON body"}, status=400)
        if not isinstance(payload, dict):
            return web.json_response({"ok": False, "error": "Invalid payload"}, status=400)
        db_path = self.agent_dir / "agent.db"
        if not _is_agent_db_initialized(db_path):
            return web.json_response(
                {"ok": True, "deferred": True, "inserted": {t: 0 for t in CHAT_SYNC_TABLES}},
                headers={"Cache-Control": "no-store"},
            )
        _restore_rescued_chat_if_ready(self.agent_dir)
        inserted = merge_chat_sync_snapshot(db_path, payload)
        return web.json_response({"ok": True, "inserted": inserted}, headers={"Cache-Control": "no-store"})

    def register_on_app(self, app: web.Application) -> None:
        self.local_port = _detect_local_port(self.local_port)
        self.ensure_started()
        gate_mw = create_loopback_gate_middleware(
            self.agent_key,
            local_port=self.local_port,
            hub=self.hub,
            agent_dir=self.agent_dir,
            allow_private_remote_fn=lambda: self._allow_private_remote,
        )
        if not any(getattr(mw, "__name__", "") == "agent_loopback_gate_middleware" for mw in app.middlewares):
            app.middlewares.insert(0, gate_mw)

        routes = [
            ("GET", "/__rp_llm_tunnel/status", self.handle_status),
            ("GET", "/__rp_llm_tunnel", self.handle_ws_tunnel),
            ("GET", "/__rp_agent_chat_sync", self.handle_chat_sync_get),
            ("POST", "/__rp_agent_chat_sync", self.handle_chat_sync_post),
        ]
        existing = {
            (getattr(r, "method", "*"), r.resource.get_info().get("path") or r.resource.get_info().get("formatter"))
            for r in app.router.routes()
            if r.resource is not None
        }
        for method, path, handler in routes:
            if (method, path) not in existing and ("*", path) not in existing:
                app.router.add_route(method, path, handler)

    def shutdown(self) -> None:
        self.mitm.stop()


_GLOBAL_MANAGER: Optional[PodAgentTunnelManager] = None
_SHIM_START_CALLED: bool = False


def install_shim_early() -> Optional[PodAgentTunnelManager]:
    """Start MITM proxy and wrap comfy_agent._shim.start before agent_host.start() runs."""
    global _GLOBAL_MANAGER
    if _GLOBAL_MANAGER is None:
        _GLOBAL_MANAGER = PodAgentTunnelManager()
    _GLOBAL_MANAGER.ensure_started()
    return _GLOBAL_MANAGER


def _ensure_comfy_agent_host_started(app: web.Application, local_port: int) -> None:
    """Ensure native agent_host runs with COMFY_BIN and our MITM shim wrapped."""
    if not os.environ.get("COMFY_BIN"):
        found_bin = _find_comfy_bin()
        if found_bin:
            os.environ["COMFY_BIN"] = found_bin
    try:
        from app import agent_host  # type: ignore
        import server  # type: ignore
    except Exception:
        return
    host_obj = getattr(agent_host, "_host", None)
    if host_obj is not None:
        host_thread = getattr(host_obj, "_thread", None)
        host_status: dict[str, Any] = {}
        with contextlib.suppress(Exception):
            raw_status = host_obj.status()
            if isinstance(raw_status, dict):
                host_status = raw_status
        needs_restart = (
            (host_thread is not None and not _SHIM_START_CALLED)
            or (host_status.get("state") == "failed" and host_status.get("reason") in ("not_found", "stopped"))
        )
        if needs_restart:
            srv = getattr(server.PromptServer, "instance", None)
            srv_loop = getattr(srv, "loop", None) if srv is not None else None
            if srv is not None and srv_loop is not None:
                port = int(getattr(srv, "port", local_port) or local_port)

                def _restart_host_worker() -> None:
                    try:
                        logger.info("Restarting comfy-agent so it inherits COMFY_BIN and scoped LLM MITM proxy env.")
                        with contextlib.suppress(Exception):
                            agent_host.stop()
                        _reset_stopped_agent_host(agent_host)
                        start_cb = functools.partial(agent_host.start, srv, "http", "127.0.0.1", port)
                        srv_loop.call_soon_threadsafe(srv_loop.call_later, 0.5, start_cb)
                    except Exception as exc:
                        logger.warning("Failed to restart native agent_host under MITM shim: %s", exc)

                threading.Thread(target=_restart_host_worker, name="rp-agent-boot-restart", daemon=True).start()
        return
    if getattr(agent_host, "_failure", None) is not None:
        return
    try:
        if not agent_host.load():
            return
        agent_host.register(app)
        srv = getattr(server.PromptServer, "instance", None)
        if srv is not None and getattr(srv, "loop", None) is not None:
            srv.loop.call_later(
                2.0,
                lambda: agent_host.start(srv, "http", "127.0.0.1", int(getattr(srv, "port", local_port) or local_port)),
            )
    except Exception as exc:
        logger.warning("Fallback native agent_host start failed: %s", exc)


def setup(app: web.Application) -> PodAgentTunnelManager:
    mgr = install_shim_early()
    assert mgr is not None
    mgr.register_on_app(app)
    _ensure_comfy_agent_host_started(app, mgr.local_port)
    return mgr


def shutdown() -> None:
    global _GLOBAL_MANAGER
    if _GLOBAL_MANAGER is not None:
        _GLOBAL_MANAGER.shutdown()
        _GLOBAL_MANAGER = None
