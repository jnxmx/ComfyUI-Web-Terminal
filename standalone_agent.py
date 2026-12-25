"""Opt-in standalone remote Comfy Agent & local LLM router support for ComfyUI-Web-Terminal.

When enabled via ``COMFY_REMOTE_AGENT_STANDALONE=1`` (or a ``.standalone_agent``
marker file next to this module), ComfyUI-Web-Terminal runs the native Agent
loopback gate + local LLM router + composer selector UI directly on the
ComfyUI host for trusted private clients (loopback, RFC1918 LAN, Tailscale),
without needing RunPod-Desktop on the client machine.
"""

from __future__ import annotations

import asyncio
import gzip
import logging
import os
import re
import zlib
from pathlib import Path
from typing import Any, Callable, Optional

import aiohttp
from aiohttp import web

try:
    from .llm_providers.router import LLMRouter
    from .pod_agent_tunnel import (
        PodAgentTunnelManager,
        _FORWARDED_HEADER_KEYS,
        is_trusted_private_remote,
    )
except ImportError:  # pragma: no cover - flat execution fallback
    from llm_providers.router import LLMRouter  # type: ignore
    from pod_agent_tunnel import (  # type: ignore
        PodAgentTunnelManager,
        _FORWARDED_HEADER_KEYS,
        is_trusted_private_remote,
    )

logger = logging.getLogger("ComfyUI-Web-Terminal.standalone_agent")

PLUGIN_DIR = Path(__file__).resolve().parent
WEB_ASSETS_DIR = PLUGIN_DIR / "web_assets"
MARKER_FILE = PLUGIN_DIR / ".standalone_agent"

ALLOWED_CLOUD_PROXY_HOSTS = frozenset({"api.comfy.org", "cloud.comfy.org", "platform.comfy.org"})
_CLOUD_PROXY_SKIP_REQ_HEADERS = frozenset(
    {
        "host",
        "origin",
        "referer",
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
_CLOUD_PROXY_SKIP_RESP_HEADERS = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailers",
        "transfer-encoding",
        "upgrade",
        "content-length",
        "content-encoding",
        "set-cookie",
    }
)

GUEST_AUTH_SCRIPT_TAG = b'<script src="/__rp_bridge/guest_auth.js"></script>'
LOCAL_BOOTSTRAP_SCRIPT_TAG = (
    b"<script>window.__rpGuestDisabled=false;window.__rpCloudProxyEnabled=true;</script>"
)
PASSTHROUGH_BOOTSTRAP_SCRIPT_TAG = (
    b'<script>window.__rpGuestDisabled=true;window.__rpCloudProxyEnabled=true;'
    b'try{if(window.localStorage.getItem("comfy_api_key")==="rp_guest_offline_key")'
    b'{window.localStorage.removeItem("comfy_api_key");}}catch(_e){}</script>'
)
GUEST_CLEANUP_SCRIPT_TAG = PASSTHROUGH_BOOTSTRAP_SCRIPT_TAG
MODEL_SELECTOR_SCRIPT_TAG = b'<script src="/__rp_bridge/agent_model_selector.js"></script>'
_HEAD_OPEN_RE = re.compile(rb"(<head\b[^>]*>)", re.IGNORECASE)
_BODY_CLOSE_RE = re.compile(rb"</body>", re.IGNORECASE)
_TRUTHY_VALUES = frozenset({"1", "true", "yes", "on"})


def is_standalone_enabled(
    *,
    marker_path: Optional[Path] = None,
    env: Optional[dict[str, str]] = None,
) -> bool:
    """Return True only when opt-in standalone remote agent mode is explicitly enabled."""
    src_env = env if env is not None else os.environ
    raw = str(src_env.get("COMFY_REMOTE_AGENT_STANDALONE") or "").strip().lower()
    if raw in _TRUTHY_VALUES:
        return True
    target_marker = marker_path if marker_path is not None else MARKER_FILE
    try:
        return target_marker.is_file()
    except OSError:
        return False


def _is_allowed_standalone_request(request: web.Request) -> bool:
    has_forwarded = any(h.lower() in _FORWARDED_HEADER_KEYS for h in request.headers)
    if has_forwarded:
        return False
    return is_trusted_private_remote(request.remote)


def _inject_standalone_html(html_bytes: bytes, *, inject_guest_auth: bool = True) -> bytes:
    out = html_bytes
    bootstrap_tag = LOCAL_BOOTSTRAP_SCRIPT_TAG if inject_guest_auth else PASSTHROUGH_BOOTSTRAP_SCRIPT_TAG
    head_block = bootstrap_tag + b"\n" + GUEST_AUTH_SCRIPT_TAG
    if bootstrap_tag not in out or GUEST_AUTH_SCRIPT_TAG not in out:
        if _HEAD_OPEN_RE.search(out):
            out = _HEAD_OPEN_RE.sub(rb"\1\n" + head_block, out, count=1)
        else:
            out = head_block + b"\n" + out

    if MODEL_SELECTOR_SCRIPT_TAG not in out:
        if _BODY_CLOSE_RE.search(out):
            out = _BODY_CLOSE_RE.sub(MODEL_SELECTOR_SCRIPT_TAG + b"\n</body>", out, count=1)
        else:
            out = out + b"\n" + MODEL_SELECTOR_SCRIPT_TAG
    return out


def _decode_response_body(raw: bytes, encoding: str) -> bytes:
    enc = (encoding or "").strip().lower()
    if not raw:
        return raw
    try:
        if enc == "gzip":
            return gzip.decompress(raw)
        if enc == "deflate":
            try:
                return zlib.decompress(raw)
            except zlib.error:
                return zlib.decompress(raw, -zlib.MAX_WBITS)
    except Exception:
        return raw
    return raw


def create_standalone_html_middleware(passthrough_fn: Optional[Callable[[], bool]] = None):
    """Inject UI selector and conditional guest_auth.js into GET / / /index.html for private clients."""

    @web.middleware
    async def standalone_html_inject_middleware(request: web.Request, handler):
        response = await handler(request)
        if request.method != "GET" or request.path not in ("/", "/index.html"):
            return response
        if int(getattr(response, "status", 0) or 0) != 200:
            return response
        if not _is_allowed_standalone_request(request):
            return response

        raw_bytes: Optional[bytes] = None
        if isinstance(response, web.FileResponse):
            file_path = getattr(response, "_path", None)
            if file_path is not None:
                try:
                    raw_bytes = Path(file_path).read_bytes()
                except OSError:
                    return response
        elif isinstance(response, web.Response):
            ctype = (getattr(response, "content_type", "") or "").lower()
            if "html" in ctype and response.body is not None:
                raw_bytes = _decode_response_body(
                    bytes(response.body),
                    response.headers.get("Content-Encoding", ""),
                )

        if raw_bytes is None:
            return response
        inject_guest = not bool(passthrough_fn()) if passthrough_fn is not None else True
        req_bootstrap = LOCAL_BOOTSTRAP_SCRIPT_TAG if inject_guest else PASSTHROUGH_BOOTSTRAP_SCRIPT_TAG
        if req_bootstrap in raw_bytes and GUEST_AUTH_SCRIPT_TAG in raw_bytes and MODEL_SELECTOR_SCRIPT_TAG in raw_bytes:
            return response

        patched = _inject_standalone_html(raw_bytes, inject_guest_auth=inject_guest)
        headers = {
            k: v
            for k, v in response.headers.items()
            if k.lower()
            not in ("content-length", "content-encoding", "content-type", "etag", "last-modified")
        }
        headers["Cache-Control"] = "no-store, must-revalidate"
        return web.Response(
            body=patched,
            status=response.status,
            headers=headers,
            content_type="text/html",
            charset="utf-8",
        )

    return standalone_html_inject_middleware


def _safe_add_route(
    app: web.Application,
    method: str,
    path: str,
    handler: Callable[..., Any],
) -> None:
    existing = {
        (getattr(r, "method", "*"), r.resource.get_info().get("path") or r.resource.get_info().get("formatter"))
        for r in app.router.routes()
        if r.resource is not None
    }
    if (method, path) not in existing and ("*", path) not in existing:
        app.router.add_route(method, path, handler)


def setup(
    app: web.Application,
    manager: Optional[PodAgentTunnelManager],
    *,
    router: Optional[LLMRouter] = None,
    enabled: Optional[bool] = None,
) -> Optional[LLMRouter]:
    """Activate standalone remote agent mode on app when opt-in env or marker file is set."""
    active = is_standalone_enabled() if enabled is None else bool(enabled)
    if not active or manager is None:
        return None

    llm_router = router or LLMRouter()
    manager.set_allow_private_remote(True)
    manager.hub.set_local_handler(
        llm_router.stream_turn,
        is_ready=lambda: llm_router.get_selection().get("provider") != "comfy_cloud",
    )

    initial_sel = llm_router.get_selection()
    initial_passthrough = initial_sel.get("provider") == "comfy_cloud"
    manager.apply_passthrough_mode(
        initial_passthrough,
        reason="standalone initial mode",
        restart_if_changed=True,
    )

    async def handle_providers(request: web.Request) -> web.Response:
        if not _is_allowed_standalone_request(request):
            return web.json_response({"ok": False, "error": "Forbidden"}, status=403)
        force = str(request.query.get("refresh") or "").strip().lower() in _TRUTHY_VALUES
        if manager.hub.supports_providers_rpc:
            try:
                resp = await manager.hub.request_rpc("providers_request", {"force": force}, timeout=30.0)
                data = resp.get("data")
                if isinstance(data, dict):
                    return web.json_response(data, headers={"Cache-Control": "no-store"})
            except Exception as exc:
                logger.warning("Remote bridge providers RPC failed; falling back to local router: %s", exc)
        data = await llm_router.list_providers_async(force=force)
        return web.json_response(data, headers={"Cache-Control": "no-store"})

    async def handle_select(request: web.Request) -> web.Response:
        if not _is_allowed_standalone_request(request):
            return web.json_response({"ok": False, "error": "Forbidden"}, status=403)
        try:
            payload = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "Invalid JSON body"}, status=400)
        if not isinstance(payload, dict):
            return web.json_response({"ok": False, "error": "JSON object required"}, status=400)
        req_provider = str(payload.get("provider") or "")
        req_model = str(payload.get("model") or "")
        req_reasoning = str(payload.get("reasoning") or "")
        if manager.hub.supports_providers_rpc:
            try:
                resp = await manager.hub.request_rpc(
                    "select_request",
                    {
                        "provider": req_provider,
                        "model": req_model,
                        "reasoning": req_reasoning,
                    },
                    timeout=10.0,
                )
                data = resp.get("data")
                if isinstance(data, dict) and isinstance(data.get("selected"), dict):
                    manager.apply_passthrough_mode(
                        data["selected"].get("provider") == "comfy_cloud",
                        reason="remote bridge backend switch",
                        restart_if_changed=True,
                    )
                    return web.json_response(data, headers={"Cache-Control": "no-store"})
            except Exception as exc:
                logger.warning("Remote bridge select RPC failed; falling back to local router: %s", exc)
        selected = llm_router.set_selection(
            req_provider,
            model=req_model,
            reasoning=req_reasoning,
        )
        manager.apply_passthrough_mode(
            selected["provider"] == "comfy_cloud",
            reason="standalone backend switch",
            restart_if_changed=True,
        )
        return web.json_response({"ok": True, "selected": selected}, headers={"Cache-Control": "no-store"})

    def _make_asset_handler(filename: str):
        asset_path = WEB_ASSETS_DIR / filename

        async def _serve_asset(request: web.Request) -> web.Response:
            if not _is_allowed_standalone_request(request):
                return web.Response(status=403, text="Forbidden")
            if not asset_path.is_file():
                return web.Response(status=404, text="Not found")
            return web.Response(
                body=asset_path.read_bytes(),
                content_type="application/javascript",
                charset="utf-8",
                headers={"Cache-Control": "no-store"},
            )

        return _serve_asset

    async def handle_cloud_proxy(request: web.Request) -> web.Response:
        if not _is_allowed_standalone_request(request):
            return web.json_response({"ok": False, "error": "Forbidden"}, status=403)
        if request.method == "OPTIONS":
            return web.Response(status=204)
        host = str(request.match_info.get("host") or "").strip().lower()
        if host not in ALLOWED_CLOUD_PROXY_HOSTS:
            return web.json_response({"ok": False, "error": "Host not allowed"}, status=403)
        rel_path = str(request.match_info.get("path") or "").lstrip("/")
        raw_path_only = str(getattr(request, "raw_path", "") or "").split("?", 1)[0].lower()
        if (
            "\\" in rel_path
            or "\r" in rel_path
            or "\n" in rel_path
            or "@" in rel_path
            or any(seg == ".." for seg in rel_path.split("/"))
            or "%2e%2e" in raw_path_only
            or "%5c" in raw_path_only
            or ".." in raw_path_only.split("/")
        ):
            return web.json_response({"ok": False, "error": "Invalid path"}, status=400)

        upstream_url = f"https://{host}/{rel_path}" if rel_path else f"https://{host}/"
        if request.query_string:
            upstream_url = f"{upstream_url}?{request.query_string}"

        fwd_headers = {
            k: v
            for k, v in request.headers.items()
            if k.lower() not in _CLOUD_PROXY_SKIP_REQ_HEADERS
        }
        req_body: Optional[bytes] = None
        if request.method not in ("GET", "HEAD"):
            raw_body = await request.read()
            if raw_body:
                req_body = raw_body

        timeout = aiohttp.ClientTimeout(total=30, connect=10)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.request(
                    request.method,
                    upstream_url,
                    headers=fwd_headers,
                    data=req_body,
                    allow_redirects=False,
                ) as upstream_resp:
                    resp_body = await upstream_resp.read()
                    resp_headers = {
                        k: v
                        for k, v in upstream_resp.headers.items()
                        if k.lower() not in _CLOUD_PROXY_SKIP_RESP_HEADERS
                    }
                    if not any(k.lower() == "cache-control" for k in resp_headers):
                        resp_headers["Cache-Control"] = "no-store"
                    return web.Response(
                        body=resp_body,
                        status=upstream_resp.status,
                        reason=upstream_resp.reason,
                        headers=resp_headers,
                    )
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            logger.warning("Comfy Cloud proxy request failed (%s %s): %s", request.method, host, exc)
            return web.json_response(
                {"ok": False, "error": "Upstream Comfy Cloud request failed"},
                status=502,
            )

    _safe_add_route(app, "GET", "/__rp_bridge/llm/providers", handle_providers)
    _safe_add_route(app, "POST", "/__rp_bridge/llm/select", handle_select)
    _safe_add_route(app, "*", "/__rp_bridge/cloud_proxy/{host}/{path:.*}", handle_cloud_proxy)
    _safe_add_route(app, "*", "/__rp_bridge/cloud_proxy/{host}", handle_cloud_proxy)
    _safe_add_route(app, "GET", "/__rp_bridge/guest_auth.js", _make_asset_handler("guest_auth.js"))
    _safe_add_route(app, "GET", "/__rp_bridge/agent_model_selector.js", _make_asset_handler("agent_model_selector.js"))

    if not any(getattr(mw, "__name__", "") == "standalone_html_inject_middleware" for mw in app.middlewares):
        app.middlewares.append(create_standalone_html_middleware(passthrough_fn=lambda: manager.hub.passthrough))

    logger.info(
        "Standalone remote agent mode ENABLED (provider=%s, trusted private LAN/Tailscale clients only).",
        initial_sel.get("provider"),
    )
    return llm_router
