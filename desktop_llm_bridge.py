"""Standalone Mac/Desktop LLM bridge connecting Comfy Desktop remotes to local CLIs.

When running with ``--watch-comfy-desktop`` (for example under a macOS
``launchd`` LaunchAgent), this daemon monitors whether ``Comfy Desktop`` is
open, discovers remote ComfyUI hosts from ``installations.json``, and keeps a
WebSocket tunnel open to ``/__rp_llm_tunnel`` on each reachable standalone
ComfyUI-Web-Terminal host.

This allows remote ComfyUI instances (such as a GPU workstation on LAN/VPN)
to list and run local Mac LLM backends like Antigravity (``agy``) and OpenCode
without installing or authenticating them on the GPU machine.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import importlib.util
import json
import logging
import os
import signal
import subprocess
import sys
import types
from pathlib import Path
from typing import Any, Optional

import aiohttp

logger = logging.getLogger("ComfyUI-Web-Terminal.desktop_bridge")

REPO_ROOT = Path(__file__).resolve().parent
DEFAULT_CONFIG_PATH = Path.home() / ".config" / "comfy-llm-bridge" / "config.json"
DEFAULT_INSTALLATIONS_PATH = (
    Path.home() / "Library" / "Application Support" / "Comfy Desktop" / "installations.json"
)


def _ensure_macos_cli_path() -> None:
    """Prepend common macOS CLI directories so launchd finds agy, opencode, codex, claude."""
    extra_dirs = (
        str(Path.home() / ".local" / "bin"),
        "/opt/homebrew/bin",
        "/usr/local/bin",
    )
    current = [p for p in os.environ.get("PATH", "").split(os.pathsep) if p]
    merged: list[str] = []
    for entry in (*extra_dirs, *current):
        if entry and entry not in merged:
            merged.append(entry)
    os.environ["PATH"] = os.pathsep.join(merged)


def _load_llm_router_cls():
    """Import LLMRouter without triggering ComfyUI's top-level __init__.py."""
    if __package__:
        from .llm_providers.router import LLMRouter

        return LLMRouter

    pkg_name = "_comfy_web_terminal_bridge_pkg"
    router_full = f"{pkg_name}.llm_providers.router"
    if router_full in sys.modules:
        return sys.modules[router_full].LLMRouter

    pkg = types.ModuleType(pkg_name)
    pkg.__path__ = [str(REPO_ROOT)]
    sys.modules[pkg_name] = pkg

    for sub in (
        "config",
        "llm_providers",
        "llm_providers.anthropic_sse",
        "llm_providers.agy_cli",
        "llm_providers.claude_cli",
        "llm_providers.codex_oauth",
        "llm_providers.local_openai",
        "llm_providers.opencode_cli",
        "llm_providers.router",
    ):
        target = REPO_ROOT.joinpath(*sub.split("."))
        file_path = target / "__init__.py" if target.is_dir() else target.with_suffix(".py")
        full_name = f"{pkg_name}.{sub}"
        spec = importlib.util.spec_from_file_location(
            full_name,
            file_path,
            submodule_search_locations=[str(target)] if target.is_dir() else None,
        )
        if spec is None or spec.loader is None:
            raise ImportError(f"Failed to load module {full_name} from {file_path}")
        mod = importlib.util.module_from_spec(spec)
        sys.modules[full_name] = mod
        spec.loader.exec_module(mod)
    return sys.modules[router_full].LLMRouter


def normalize_origin(raw_url: str) -> Optional[str]:
    """Normalize an HTTP(S) URL to scheme://host[:port] without trailing slash."""
    cleaned = str(raw_url or "").strip().rstrip("/")
    if not cleaned.startswith(("http://", "https://")):
        return None
    return cleaned


def discover_comfy_desktop_remotes(
    installations_path: Path = DEFAULT_INSTALLATIONS_PATH,
) -> list[str]:
    """Return deduplicated HTTP(S) remote URLs configured in Comfy Desktop."""
    if not installations_path.is_file():
        return []
    try:
        raw = json.loads(installations_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(raw, list):
        return []

    urls: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        if str(item.get("sourceId") or "").strip().lower() != "remote":
            continue
        origin = normalize_origin(str(item.get("remoteUrl") or ""))
        if origin and origin not in seen:
            seen.add(origin)
            urls.append(origin)
    return urls


def is_comfy_desktop_running() -> bool:
    """Return True when Comfy Desktop is running on macOS."""
    if sys.platform != "darwin":
        return True
    try:
        proc = subprocess.run(
            ["pgrep", "-x", "Comfy Desktop"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=3,
            check=False,
        )
        return proc.returncode == 0
    except Exception:
        return False


def _to_ws_url(http_origin: str) -> str:
    base = http_origin.rstrip("/")
    if base.startswith("https://"):
        return "wss://" + base[8:] + "/__rp_llm_tunnel"
    if base.startswith("http://"):
        return "ws://" + base[7:] + "/__rp_llm_tunnel"
    return base + "/__rp_llm_tunnel"


class RemoteTargetBridge:
    """Maintains a single persistent WS bridge to one remote ComfyUI host."""

    def __init__(
        self,
        origin: str,
        router: Any,
        *,
        on_mode_change: Optional[Callable[[bool, str], Any]] = None,
    ) -> None:
        self.origin = origin.rstrip("/")
        self.router = router
        self._on_mode_change = on_mode_change
        self._send_lock = asyncio.Lock()
        self._active_requests: dict[str, asyncio.Task[None]] = {}
        self._active_ws: Optional[aiohttp.ClientWebSocketResponse] = None

    async def sync_mode(self, passthrough: bool) -> None:
        ws = self._active_ws
        if ws is not None and not ws.closed:
            with contextlib.suppress(Exception):
                await self._send_frame(ws, {"type": "set_mode", "passthrough": bool(passthrough)})

    async def _send_frame(self, ws: aiohttp.ClientWebSocketResponse, frame: dict[str, Any]) -> None:
        async with self._send_lock:
            if not ws.closed:
                await ws.send_str(json.dumps(frame))

    async def _handle_llm_request(
        self,
        ws: aiohttp.ClientWebSocketResponse,
        req_id: str,
        payload: dict[str, Any],
    ) -> None:
        try:
            async for chunk in self.router.stream_turn(payload):
                if chunk:
                    await self._send_frame(
                        ws,
                        {"type": "llm_sse_chunk", "id": req_id, "data": chunk},
                    )
            await self._send_frame(ws, {"type": "llm_done", "id": req_id})
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("[%s] LLM request %s failed: %s", self.origin, req_id, exc)
            with contextlib.suppress(Exception):
                await self._send_frame(
                    ws,
                    {
                        "type": "llm_error",
                        "id": req_id,
                        "status": 502,
                        "message": str(exc),
                    },
                )
        finally:
            self._active_requests.pop(req_id, None)

    async def _handle_providers_request(
        self,
        ws: aiohttp.ClientWebSocketResponse,
        req_id: str,
        force: bool,
    ) -> None:
        try:
            data = await self.router.list_providers_async(force=force)
        except Exception as exc:
            logger.warning("[%s] providers_request failed: %s", self.origin, exc)
            data = {
                "ok": False,
                "error": str(exc),
                "selected": self.router.get_selection(),
                "providers": [],
            }
        with contextlib.suppress(Exception):
            await self._send_frame(
                ws,
                {"type": "providers_response", "id": req_id, "data": data},
            )

    async def _handle_select_request(
        self,
        ws: aiohttp.ClientWebSocketResponse,
        req_id: str,
        frame: dict[str, Any],
    ) -> None:
        try:
            sel = self.router.set_selection(
                str(frame.get("provider") or ""),
                model=str(frame.get("model") or ""),
                reasoning=str(frame.get("reasoning") or ""),
            )
            pt = sel.get("provider") == "comfy_cloud"
            await self._send_frame(
                ws,
                {"type": "set_mode", "passthrough": pt},
            )
            if self._on_mode_change is not None:
                res = self._on_mode_change(pt, self.origin)
                if asyncio.iscoroutine(res):
                    await res
            data: dict[str, Any] = {"ok": True, "selected": sel}
        except Exception as exc:
            logger.warning("[%s] select_request failed: %s", self.origin, exc)
            data = {"ok": False, "error": str(exc)}
        with contextlib.suppress(Exception):
            await self._send_frame(
                ws,
                {"type": "select_response", "id": req_id, "data": data},
            )

    async def _probe_status(self, session: aiohttp.ClientSession) -> bool:
        url = f"{self.origin}/__rp_llm_tunnel/status"
        try:
            async with session.get(url, timeout=aiohttp.ClientTimeout(total=4)) as resp:
                if resp.status != 200:
                    return False
                payload = await resp.json()
                return bool(isinstance(payload, dict) and payload.get("ok"))
        except Exception:
            return False

    async def run(self) -> None:
        backoff = 2.0
        was_connected = False
        ws_url = _to_ws_url(self.origin)
        timeout = aiohttp.ClientTimeout(total=None, connect=8)

        try:
            while True:
                try:
                    async with aiohttp.ClientSession(timeout=timeout, trust_env=False) as session:
                        if not await self._probe_status(session):
                            if was_connected:
                                logger.info("Disconnected from %s; waiting to reconnect.", self.origin)
                                was_connected = False
                            await asyncio.sleep(backoff)
                            backoff = min(backoff * 1.5, 20.0)
                            continue

                        async with session.ws_connect(
                            ws_url,
                            headers={"Origin": self.origin},
                            heartbeat=25.0,
                            max_msg_size=16 * 1024 * 1024,
                        ) as ws:
                            self._active_ws = ws
                            backoff = 2.0
                            was_connected = True
                            await self._send_frame(
                                ws,
                                {
                                    "type": "bridge_hello",
                                    "client": "comfy-desktop-mac-bridge",
                                    "capabilities": ["providers_rpc"],
                                },
                            )
                            sel = self.router.get_selection()
                            await self._send_frame(
                                ws,
                                {
                                    "type": "set_mode",
                                    "passthrough": sel.get("provider") == "comfy_cloud",
                                },
                            )
                            logger.info("Connected LLM bridge to %s (provider=%s)", self.origin, sel.get("provider"))

                            async for msg in ws:
                                if msg.type == aiohttp.WSMsgType.TEXT:
                                    try:
                                        frame = json.loads(msg.data)
                                    except ValueError:
                                        continue
                                    if not isinstance(frame, dict):
                                        continue
                                    ftype = frame.get("type")
                                    if ftype == "ping":
                                        await self._send_frame(ws, {"type": "pong"})
                                    elif ftype == "providers_request":
                                        req_id = str(frame.get("id") or "")
                                        if req_id:
                                            asyncio.create_task(
                                                self._handle_providers_request(ws, req_id, bool(frame.get("force")))
                                            )
                                    elif ftype == "select_request":
                                        req_id = str(frame.get("id") or "")
                                        if req_id:
                                            asyncio.create_task(self._handle_select_request(ws, req_id, frame))
                                    elif ftype == "llm_request":
                                        req_id = str(frame.get("id") or "")
                                        payload = frame.get("payload")
                                        if req_id and isinstance(payload, dict):
                                            old = self._active_requests.pop(req_id, None)
                                            if old is not None and not old.done():
                                                old.cancel()
                                            task = asyncio.create_task(self._handle_llm_request(ws, req_id, payload))
                                            self._active_requests[req_id] = task
                                    elif ftype == "llm_cancel":
                                        req_id = str(frame.get("id") or "")
                                        task = self._active_requests.pop(req_id, None)
                                        if task is not None and not task.done():
                                            task.cancel()
                                elif msg.type in (
                                    aiohttp.WSMsgType.CLOSE,
                                    aiohttp.WSMsgType.CLOSING,
                                    aiohttp.WSMsgType.CLOSED,
                                    aiohttp.WSMsgType.ERROR,
                                ):
                                    break
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    if was_connected:
                        logger.info("Bridge connection to %s lost: %s", self.origin, exc)
                        was_connected = False
                    else:
                        logger.debug("Bridge connect error for %s: %s", self.origin, exc)
                finally:
                    self._active_ws = None
                    for req_task in list(self._active_requests.values()):
                        req_task.cancel()
                    self._active_requests.clear()

                await asyncio.sleep(backoff)
                backoff = min(backoff * 1.5, 20.0)
        except asyncio.CancelledError:
            ws = self._active_ws
            if ws is not None and not ws.closed:
                with contextlib.suppress(Exception):
                    await ws.close()
            raise


class BridgeSupervisor:
    """Supervises RemoteTargetBridge tasks and optional Comfy Desktop lifecycle watching."""

    def __init__(
        self,
        router: Any,
        *,
        explicit_targets: Optional[list[str]] = None,
        watch_comfy_desktop: bool = False,
        installations_path: Path = DEFAULT_INSTALLATIONS_PATH,
        poll_interval: float = 3.0,
    ) -> None:
        self.router = router
        self.explicit_targets = [
            t for t in (normalize_origin(u) for u in (explicit_targets or [])) if t is not None
        ]
        self.watch_comfy_desktop = bool(watch_comfy_desktop)
        self.installations_path = installations_path
        self.poll_interval = max(1.0, float(poll_interval))
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._bridges: dict[str, RemoteTargetBridge] = {}
        self._stop_event = asyncio.Event()

    def stop(self) -> None:
        self._stop_event.set()

    async def _broadcast_mode(self, passthrough: bool, source_origin: str) -> None:
        for origin, bridge in list(self._bridges.items()):
            if origin != source_origin:
                await bridge.sync_mode(passthrough)

    def _desired_targets(self) -> list[str]:
        seen: set[str] = set()
        merged: list[str] = []
        candidates = list(self.explicit_targets)
        if self.watch_comfy_desktop or not candidates:
            candidates.extend(discover_comfy_desktop_remotes(self.installations_path))
        for origin in candidates:
            if origin not in seen:
                seen.add(origin)
                merged.append(origin)
        return merged

    async def _cancel_all_bridges(self) -> None:
        tasks = list(self._tasks.values())
        self._tasks.clear()
        self._bridges.clear()
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        agy_mod_name = f"{__package__}.llm_providers.agy_cli" if __package__ else "_comfy_web_terminal_bridge_pkg.llm_providers.agy_cli"
        agy_mod = sys.modules.get(agy_mod_name)
        shutdown_fn = getattr(agy_mod, "shutdown_agy_acp", None) if agy_mod is not None else None
        if callable(shutdown_fn):
            with contextlib.suppress(Exception):
                res = shutdown_fn()
                if asyncio.iscoroutine(res):
                    await res

    async def _reconcile_targets(self, desired: list[str]) -> None:
        desired_set = set(desired)
        for origin in list(self._tasks.keys()):
            if origin not in desired_set:
                self._bridges.pop(origin, None)
                task = self._tasks.pop(origin)
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
        for origin in desired:
            existing = self._tasks.get(origin)
            if existing is None or existing.done():
                bridge = RemoteTargetBridge(
                    origin,
                    self.router,
                    on_mode_change=self._broadcast_mode,
                )
                self._bridges[origin] = bridge
                self._tasks[origin] = asyncio.create_task(bridge.run(), name=f"bridge-{origin}")

    async def _prewarm_providers(self) -> None:
        try:
            res = await self.router.list_providers_async(force=True)
            ready = [p["id"] for p in res.get("providers", []) if p.get("ready")]
            logger.info("Local Mac LLM providers ready: %s", ", ".join(ready) if ready else "none")
        except Exception as exc:
            logger.warning("Failed to pre-warm LLM providers: %s", exc)

    async def run(self) -> None:
        prewarm_task = asyncio.create_task(self._prewarm_providers(), name="prewarm-providers")
        desktop_was_running: Optional[bool] = None

        try:
            while not self._stop_event.is_set():
                if self.watch_comfy_desktop:
                    running = is_comfy_desktop_running()
                    if running:
                        if desktop_was_running is not True:
                            logger.info("Comfy Desktop detected; enabling remote LLM bridges.")
                        desktop_was_running = True
                        await self._reconcile_targets(self._desired_targets())
                    else:
                        if desktop_was_running is True:
                            logger.info("Comfy Desktop closed; bridge paused.")
                        elif desktop_was_running is None:
                            logger.info("Waiting for Comfy Desktop to open...")
                        desktop_was_running = False
                        if self._tasks:
                            await self._cancel_all_bridges()
                else:
                    await self._reconcile_targets(self._desired_targets())

                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self._stop_event.wait(), timeout=self.poll_interval)
        finally:
            prewarm_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await prewarm_task
            await self._cancel_all_bridges()


def _parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="ComfyUI Desktop Mac-to-Remote LLM Bridge")
    parser.add_argument(
        "--target",
        action="append",
        default=[],
        help="Remote ComfyUI HTTP(S) origin (repeatable). If omitted, reads Comfy Desktop installations.json.",
    )
    parser.add_argument(
        "--watch-comfy-desktop",
        action="store_true",
        help="Only stay connected while Comfy Desktop is running on macOS.",
    )
    parser.add_argument(
        "--installations-path",
        type=Path,
        default=DEFAULT_INSTALLATIONS_PATH,
        help="Path to Comfy Desktop installations.json",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=DEFAULT_CONFIG_PATH,
        help="Path to persist selected provider/model/reasoning",
    )
    parser.add_argument(
        "--poll-interval",
        type=float,
        default=3.0,
        help="Seconds between Comfy Desktop / installations.json checks",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="Enable debug logging")
    return parser.parse_args(argv)


async def _async_main(args: argparse.Namespace) -> int:
    _ensure_macos_cli_path()
    LLMRouter = _load_llm_router_cls()
    router = LLMRouter(config_path=args.config)
    supervisor = BridgeSupervisor(
        router,
        explicit_targets=args.target,
        watch_comfy_desktop=args.watch_comfy_desktop,
        installations_path=args.installations_path,
        poll_interval=args.poll_interval,
    )

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, supervisor.stop)

    await supervisor.run()
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    args = _parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    return asyncio.run(_async_main(args))


if __name__ == "__main__":
    raise SystemExit(main())
