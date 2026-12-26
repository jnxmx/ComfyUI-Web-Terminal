"""Tests for ComfyUI-Web-Terminal opt-in standalone remote agent & private-IP gate."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import shutil
import ssl
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer, make_mocked_request

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_package():
    pkg_name = "web_terminal_pkg"
    if pkg_name in sys.modules:
        return sys.modules[pkg_name]
    pkg = types.ModuleType(pkg_name)
    pkg.__path__ = [str(REPO_ROOT)]
    sys.modules[pkg_name] = pkg
    for sub in (
        "config",
        "pod_agent_tunnel",
        "llm_providers",
        "llm_providers.agy_cli",
        "llm_providers.anthropic_sse",
        "llm_providers.claude_cli",
        "llm_providers.codex_oauth",
        "llm_providers.local_openai",
        "llm_providers.opencode_cli",
        "llm_providers.router",
        "standalone_agent",
    ):
        parts = sub.split(".")
        target = REPO_ROOT.joinpath(*parts)
        file_path = target / "__init__.py" if target.is_dir() else target.with_suffix(".py")
        full_name = f"{pkg_name}.{sub}"
        spec = importlib.util.spec_from_file_location(
            full_name,
            file_path,
            submodule_search_locations=[str(target)] if target.is_dir() else None,
        )
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        sys.modules[full_name] = mod
        spec.loader.exec_module(mod)
    return pkg


_load_package()
config_mod = sys.modules["web_terminal_pkg.config"]
tunnel_mod = sys.modules["web_terminal_pkg.pod_agent_tunnel"]
sse_mod = sys.modules["web_terminal_pkg.llm_providers.anthropic_sse"]
agy_mod = sys.modules["web_terminal_pkg.llm_providers.agy_cli"]
codex_mod = sys.modules["web_terminal_pkg.llm_providers.codex_oauth"]
local_openai_mod = sys.modules["web_terminal_pkg.llm_providers.local_openai"]
opencode_mod = sys.modules["web_terminal_pkg.llm_providers.opencode_cli"]
router_mod = sys.modules["web_terminal_pkg.llm_providers.router"]
standalone_mod = sys.modules["web_terminal_pkg.standalone_agent"]


class StandaloneAgentTests(unittest.IsolatedAsyncioTestCase):
    def test_is_trusted_private_remote(self):
        for good in (
            "127.0.0.1",
            "::1",
            "192.168.1.42",
            "10.0.0.5",
            "172.16.0.10",
            "100.64.0.1",
            "100.79.42.120",
            "100.127.255.254",
            "::ffff:192.168.1.5",
            "::ffff:100.79.42.120",
            "fd7a:115c:a1e0::1",
        ):
            self.assertTrue(tunnel_mod.is_trusted_private_remote(good), msg=f"expected private: {good}")

        for bad in (
            None,
            "",
            "0.0.0.0",
            "::",
            "8.8.8.8",
            "1.1.1.1",
            "100.128.0.1",
            "2001:4860:4860::8888",
            "::ffff:8.8.8.8",
            "not-an-ip",
        ):
            self.assertFalse(tunnel_mod.is_trusted_private_remote(bad), msg=f"expected untrusted: {bad}")

    async def test_loopback_gate_private_remote_vs_default_and_forwarded(self):
        agent_key = "rp_test_agent_key_12345678901234"
        hub = tunnel_mod.TunnelHub(passthrough=False)
        allow_flag = {"on": False}
        mw = tunnel_mod.create_loopback_gate_middleware(
            agent_key,
            local_port=8188,
            hub=hub,
            allow_private_remote_fn=lambda: allow_flag["on"],
        )
        seen_headers: list[tuple[str, str, str]] = []

        async def _ok_handler(request: web.Request) -> web.Response:
            seen_headers.append((request.host, request.headers.get("Origin", ""), str(request.remote)))
            return web.json_response({"ok": True})

        def _make_req(method: str, path: str, headers: dict[str, str], ip: str) -> web.Request:
            fake_transport = mock.Mock()
            fake_transport.get_extra_info.side_effect = (
                lambda name, default=None: (ip, 51234) if name == "peername" else default
            )
            return make_mocked_request(method, path, headers=headers, transport=fake_transport)

        # 1. Default (RunPod mode, allow_private_remote=False): Tailscale IP without key -> 403
        req_ts_denied = _make_req(
            "GET",
            "/api/agent/run-mode",
            {"Host": "100.79.42.120:8188"},
            "100.79.42.120",
        )
        resp1 = await mw(req_ts_denied, _ok_handler)
        self.assertEqual(resp1.status, 403)

        # 2. Standalone mode (allow_private_remote=True): Tailscale & LAN IPs without key -> 200 & normalized
        allow_flag["on"] = True
        req_ts_ok = _make_req(
            "POST",
            "/api/agent/run-mode",
            {"Host": "100.79.42.120:8188", "Origin": "http://100.79.42.120:8188"},
            "100.79.42.120",
        )
        resp2 = await mw(req_ts_ok, _ok_handler)
        self.assertEqual(resp2.status, 200)
        self.assertEqual(seen_headers[-1], ("127.0.0.1:8188", "http://127.0.0.1:8188", "127.0.0.1"))

        # 3. Standalone mode still rejects public IPs without key -> 403
        req_pub = _make_req(
            "GET",
            "/api/agent/run-mode",
            {"Host": "example.com"},
            "203.0.113.9",
        )
        resp3 = await mw(req_pub, _ok_handler)
        self.assertEqual(resp3.status, 403)

        # 4. Standalone mode rejects private IP if X-Forwarded-For is present (reverse proxy) -> 403
        req_fwd = _make_req(
            "GET",
            "/api/agent/run-mode",
            {"Host": "192.168.1.5:8188", "X-Forwarded-For": "203.0.113.9"},
            "192.168.1.5",
        )
        resp4 = await mw(req_fwd, _ok_handler)
        self.assertEqual(resp4.status, 403)

    @unittest.skipUnless(shutil.which("openssl"), "openssl required for MITM cert generation")
    async def test_mitm_proxy_uses_local_handler_when_no_ws_tunnel(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            hub = tunnel_mod.TunnelHub(passthrough=False)
            seen_models: list[str] = []

            async def _local_stream(body: dict[str, object]):
                seen_models.append(str(body.get("model") or ""))
                yield 'event: message_start\ndata: {"type": "message_start", "message": {"id": "msg_1", "type": "message", "role": "assistant", "content": [], "model": "local-test", "stop_reason": null, "usage": {"input_tokens": 1, "output_tokens": 0}}}\n\n'
                yield 'event: content_block_start\ndata: {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}\n\n'
                yield 'event: content_block_delta\ndata: {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Standalone OK"}}\n\n'
                yield 'event: content_block_stop\ndata: {"type": "content_block_stop", "index": 0}\n\n'
                yield 'event: message_delta\ndata: {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": null}, "usage": {"output_tokens": 2}}\n\n'
                yield 'event: message_stop\ndata: {"type": "message_stop"}\n\n'

            hub.set_local_handler(_local_stream)
            mitm = tunnel_mod.CloudMITMProxy(hub, tmp_path / "certs", agent_dir=tmp_path / "agent")
            with mock.patch.object(tunnel_mod, "_ensure_windows_ca_trusted", return_value=True):
                port = mitm.start()
            try:
                ssl_ctx = ssl.create_default_context(cafile=str(mitm.ca_pem))
                proxy_url = f"http://127.0.0.1:{port}"
                connector = aiohttp.TCPConnector(ssl=ssl_ctx)
                async with aiohttp.ClientSession(connector=connector) as sess:
                    async with sess.post(
                        "https://api.comfy.org/v1/messages",
                        json={"model": "claude-opus-5-5", "stream": True, "messages": [{"role": "user", "content": "hi"}]},
                        proxy=proxy_url,
                    ) as resp:
                        self.assertEqual(resp.status, 200)
                        body_txt = await resp.text()
                self.assertEqual(seen_models, ["claude-opus-5-5"])
                self.assertIn("Standalone OK", body_txt)
            finally:
                mitm.stop()

    async def test_tunnel_hub_register_ws_fails_orphaned_pending_requests(self):
        loop = asyncio.get_running_loop()
        hub = tunnel_mod.TunnelHub(passthrough=False)
        ws1 = mock.Mock(closed=False)
        ws2 = mock.Mock(closed=False)

        hub.register_ws(loop, ws1)
        q: asyncio.Queue[dict[str, object]] = asyncio.Queue()
        fut: asyncio.Future[dict[str, object]] = loop.create_future()
        hub._pending["req_1"] = (loop, q)
        hub._rpc_pending["rpc_1"] = (loop, fut)

        replaced = hub.register_ws(loop, ws2)
        self.assertIs(replaced, ws1)
        await asyncio.sleep(0)

        err_frame = q.get_nowait()
        self.assertEqual(err_frame["type"], "llm_error")
        self.assertEqual(err_frame["status"], 503)
        self.assertIn("replaced", str(err_frame["message"]).lower())
        with self.assertRaises(RuntimeError):
            fut.result()

        # Stale unregister of ws1 must NOT clear ws2
        hub.unregister_ws(ws1)
        self.assertTrue(hub.is_connected)
        self.assertIs(hub._ws, ws2)

    async def test_mitm_does_not_fallback_to_comfy_cloud_local_handler_and_waits_for_bridge_reconnect(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            hub = tunnel_mod.TunnelHub(passthrough=False)
            hub._had_remote_ws = True
            hub.RECONNECT_WAIT_S = 0.6
            local_calls = 0

            async def _local_should_not_run(_body: dict[str, object]):
                nonlocal local_calls
                local_calls += 1
                raise RuntimeError("Unsupported desktop LLM provider: comfy_cloud")
                yield  # pragma: no cover

            hub.set_local_handler(_local_should_not_run, is_ready=lambda: False)
            mitm = tunnel_mod.CloudMITMProxy(hub, tmp_path / "certs", agent_dir=tmp_path / "agent")
            with mock.patch.object(tunnel_mod, "_ensure_windows_ca_trusted", return_value=True):
                port = mitm.start()
            try:
                ssl_ctx = ssl.create_default_context(cafile=str(mitm.ca_pem))
                proxy_url = f"http://127.0.0.1:{port}"
                connector = aiohttp.TCPConnector(ssl=ssl_ctx)
                async with aiohttp.ClientSession(connector=connector) as sess:
                    # Case A: bridge stays down -> clean HTTP 503, local handler never called
                    async with sess.post(
                        "https://api.comfy.org/v1/messages",
                        json={"model": "claude-opus-5-5", "stream": True, "messages": [{"role": "user", "content": "hi"}]},
                        proxy=proxy_url,
                    ) as resp:
                        self.assertEqual(resp.status, 503)
                        err_body = await resp.text()
                    self.assertEqual(local_calls, 0)
                    self.assertNotIn("Unsupported desktop LLM provider", err_body)

                    # Case B: bridge reconnects mid-wait -> request succeeds over reconnected WS
                    loop = asyncio.get_running_loop()

                    class _FakeWS:
                        closed = False

                        async def send_str(self, raw: str) -> None:
                            frame = json.loads(raw)
                            if frame.get("type") == "llm_request":
                                rid = frame["id"]
                                hub.dispatch_ws_frame(
                                    {
                                        "type": "llm_sse_chunk",
                                        "id": rid,
                                        "data": 'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"Reconnected OK"}}\n\n',
                                    }
                                )
                                hub.dispatch_ws_frame({"type": "llm_done", "id": rid})

                    async def _reconnect() -> None:
                        await asyncio.sleep(0.15)
                        hub.register_ws(loop, _FakeWS())  # type: ignore[arg-type]

                    reconn_task = asyncio.create_task(_reconnect())
                    async with sess.post(
                        "https://api.comfy.org/v1/messages",
                        json={"model": "claude-opus-5-5", "stream": True, "messages": [{"role": "user", "content": "hi"}]},
                        proxy=proxy_url,
                    ) as resp2:
                        self.assertEqual(resp2.status, 200)
                        body2 = await resp2.text()
                    await reconn_task
                    self.assertEqual(local_calls, 0)
                    self.assertIn("Reconnected OK", body2)
            finally:
                mitm.stop()

    def test_macos_persistent_cert_dir_and_ca_trust_helper(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            with mock.patch.object(tunnel_mod.os, "name", "posix"), mock.patch.object(
                tunnel_mod.sys, "platform", "darwin"
            ):
                mgr = tunnel_mod.PodAgentTunnelManager(agent_dir=tmp_path / "agent", local_port=8000)
                self.assertEqual(mgr.cert_dir, tmp_path / "agent" / "mitm_ca")

            # 1) Already trusted -> verify-cert returns 0, add-trusted-cert not called
            ca_tmp = tmp_path / "ca.pem"
            leaf_tmp = tmp_path / "leaf.pem"
            ca_tmp.write_text("CA", encoding="utf-8")
            leaf_tmp.write_text("LEAF", encoding="utf-8")
            calls: list[list[str]] = []

            def _fake_verify_ok(cmd, **_kwargs):
                calls.append(list(cmd))
                return mock.Mock(returncode=0, stdout="", stderr="")

            with mock.patch.object(tunnel_mod.sys, "platform", "darwin"), mock.patch.object(
                tunnel_mod.subprocess, "run", side_effect=_fake_verify_ok
            ):
                self.assertTrue(tunnel_mod._ensure_macos_ca_trusted(ca_tmp, leaf_tmp))
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][:2], ["security", "verify-cert"])

            # 2) Untrusted inside temp dir -> skips add-trusted-cert prompt
            calls.clear()

            def _fake_verify_fail(cmd, **_kwargs):
                calls.append(list(cmd))
                if cmd[1] == "verify-cert":
                    return mock.Mock(returncode=1, stdout="", stderr="untrusted")
                return mock.Mock(returncode=0, stdout="", stderr="")

            with mock.patch.object(tunnel_mod.sys, "platform", "darwin"), mock.patch.dict(
                os.environ, {"RP_SKIP_MACOS_KEYCHAIN_PROMPT": ""}, clear=False
            ), mock.patch.object(tunnel_mod.subprocess, "run", side_effect=_fake_verify_fail):
                self.assertFalse(tunnel_mod._ensure_macos_ca_trusted(ca_tmp, leaf_tmp))
            self.assertEqual(len(calls), 1)

            # 3) Untrusted outside temp dir -> invokes add-trusted-cert
            calls.clear()
            orig_resolve = Path.resolve

            def _fake_resolve(self_path: Path, *args, **kwargs):
                if self_path == ca_tmp:
                    return Path("/Users/example/ComfyUI/user/__agent/mitm_ca/ca.pem")
                return orig_resolve(self_path, *args, **kwargs)

            with mock.patch.object(tunnel_mod.sys, "platform", "darwin"), mock.patch.dict(
                os.environ, {"RP_SKIP_MACOS_KEYCHAIN_PROMPT": ""}, clear=False
            ), mock.patch.object(Path, "resolve", _fake_resolve), mock.patch.object(
                tunnel_mod.subprocess, "run", side_effect=_fake_verify_fail
            ):
                self.assertTrue(tunnel_mod._ensure_macos_ca_trusted(ca_tmp, leaf_tmp))
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[1][:6], ["security", "add-trusted-cert", "-r", "trustRoot", "-p", "ssl"])

    async def test_standalone_setup_disabled_by_default_and_works_when_enabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            index_file = tmp_path / "index.html"
            index_file.write_text("<html><head><title>Comfy</title></head><body><div id='app'></div></body></html>", encoding="utf-8")

            # Disabled by default -> returns None and leaves allow_private_remote False
            mgr_off = tunnel_mod.PodAgentTunnelManager(
                agent_dir=tmp_path / "agent_off",
                cert_dir=tmp_path / "certs_off",
                local_port=8188,
            )
            app_off = web.Application()
            with (
                mock.patch.dict(os.environ, {"COMFY_REMOTE_AGENT_STANDALONE": ""}, clear=False),
                mock.patch.object(standalone_mod, "MARKER_FILE", tmp_path / "missing.standalone_agent"),
            ):
                self.assertIsNone(standalone_mod.setup(app_off, mgr_off))
                self.assertFalse(mgr_off._allow_private_remote)

            # Enabled via opt-in -> routes registered, FileResponse injected, selection toggles passthrough
            mgr = tunnel_mod.PodAgentTunnelManager(
                agent_dir=tmp_path / "agent_on",
                cert_dir=tmp_path / "certs_on",
                local_port=8188,
            )
            mgr.register_on_app = lambda _app: None  # avoid starting MITM sockets if skipped
            cfg_path = tmp_path / "standalone_cfg.json"
            router = router_mod.LLMRouter(config_path=cfg_path)

            app = web.Application()
            app.router.add_get("/", lambda _req: web.FileResponse(index_file))
            with mock.patch.dict(os.environ, {"COMFY_REMOTE_AGENT_STANDALONE": "1"}, clear=False):
                with mock.patch.object(
                    router,
                    "list_providers",
                    return_value={
                        "ok": True,
                        "selected": router.get_selection(),
                        "providers": [{"id": "comfy_cloud", "label": "Comfy Cloud (Native)", "ready": True, "models": []}],
                    },
                ):
                    installed = standalone_mod.setup(app, mgr, router=router)
                    self.assertIs(installed, router)
                    self.assertTrue(mgr._allow_private_remote)
                    self.assertTrue(mgr.hub.passthrough)

                    async with TestClient(TestServer(app)) as client:
                        # 1. HTML injection on FileResponse in default comfy_cloud passthrough=True:
                        #    injects passthrough bootstrap + guest_auth.js (for CORS proxy) + agent_model_selector.js
                        r_html = await client.get("/")
                        self.assertEqual(r_html.status, 200)
                        html_txt = await r_html.text()
                        self.assertIn("window.__rpGuestDisabled=true;window.__rpCloudProxyEnabled=true;", html_txt)
                        self.assertIn('<script src="/__rp_bridge/guest_auth.js"></script>', html_txt)
                        self.assertIn("rp_guest_offline_key", html_txt)
                        self.assertIn('<script src="/__rp_bridge/agent_model_selector.js"></script>', html_txt)
                        self.assertLess(html_txt.index("__rpGuestDisabled=true"), html_txt.index("guest_auth.js"))
                        self.assertLess(html_txt.index("guest_auth.js"), html_txt.index("</head>"))
                        self.assertLess(html_txt.index("agent_model_selector.js"), html_txt.index("</body>"))

                        # 2. Static JS assets served
                        for js_path in ("/__rp_bridge/guest_auth.js", "/__rp_bridge/agent_model_selector.js"):
                            r_js = await client.get(js_path)
                            self.assertEqual(r_js.status, 200)
                            self.assertIn("javascript", r_js.headers.get("Content-Type", ""))

                        # 3. Providers & select toggle passthrough; local backend injects local bootstrap + guest_auth.js
                        r_prov = await client.get("/__rp_bridge/llm/providers")
                        self.assertEqual(r_prov.status, 200)
                        self.assertTrue((await r_prov.json())["ok"])

                        r_sel_local = await client.post(
                            "/__rp_bridge/llm/select",
                            json={"provider": "opencode", "model": "japan/qwen4", "reasoning": ""},
                        )
                        self.assertEqual(r_sel_local.status, 200)
                        self.assertFalse(mgr.hub.passthrough)

                        r_html_local = await client.get("/")
                        self.assertEqual(r_html_local.status, 200)
                        html_local = await r_html_local.text()
                        self.assertIn("window.__rpGuestDisabled=false;window.__rpCloudProxyEnabled=true;", html_local)
                        self.assertIn('<script src="/__rp_bridge/guest_auth.js"></script>', html_local)
                        self.assertLess(html_local.index("__rpGuestDisabled=false"), html_local.index("guest_auth.js"))
                        self.assertLess(html_local.index("guest_auth.js"), html_local.index("</head>"))

                        r_sel_cloud = await client.post(
                            "/__rp_bridge/llm/select",
                            json={"provider": "comfy_cloud", "model": "", "reasoning": ""},
                        )
                        self.assertEqual(r_sel_cloud.status, 200)
                        self.assertTrue(mgr.hub.passthrough)

                        # 4. Forwarded proxy headers blocked with 403
                        r_fwd = await client.get("/__rp_bridge/llm/providers", headers={"X-Forwarded-For": "203.0.113.5"})
                        self.assertEqual(r_fwd.status, 403)

    def test_opencode_config_models_ready_without_cli_binary(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = Path(tmp) / "opencode"
            cfg_dir.mkdir()
            (cfg_dir / "opencode.json").write_text(
                json.dumps(
                    {
                        "providers": {
                            "strata_srv": {
                                "package": "@opencode/ai/providers/openai-compatible",
                                "settings": {"baseURL": "http://127.0.0.1:8080/v1", "apiKey": "k"},
                                "models": {
                                    "qwen-abliterated": {"modelID": "qwen-abliterated", "name": "Qwen Abliterated"},
                                    "disabled-one": {"modelID": "x", "disabled": True},
                                },
                            },
                            "builtin": {"models": {"beam-free": {}}},
                        }
                    }
                ),
                encoding="utf-8",
            )
            with (
                mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": tmp}, clear=False),
                mock.patch.object(opencode_mod, "resolve_opencode_bin", return_value=None),
            ):
                os.environ.pop("OPENCODE_CONFIG", None)
                info = opencode_mod.probe_opencode_readiness()
        self.assertTrue(info["ready"])
        self.assertEqual(info["reason"], "Ready (opencode.json direct)")
        self.assertEqual([m["id"] for m in info["models"]], ["strata_srv/qwen-abliterated"])

    async def test_remote_bridge_ws_providers_and_select_rpc(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            mgr = tunnel_mod.PodAgentTunnelManager(
                agent_dir=tmp_path / "agent",
                cert_dir=tmp_path / "certs",
                local_port=8188,
            )
            mgr.ensure_started = lambda: 0  # type: ignore[method-assign]
            cfg_path = tmp_path / "standalone_cfg.json"
            router = router_mod.LLMRouter(config_path=cfg_path)

            app = web.Application()
            mgr.register_on_app(app)
            with (
                mock.patch.dict(os.environ, {"COMFY_REMOTE_AGENT_STANDALONE": "1"}, clear=False),
                mock.patch.object(
                    router,
                    "list_providers",
                    return_value={
                        "ok": True,
                        "selected": {"provider": "comfy_cloud", "model": "", "reasoning": ""},
                        "providers": [{"id": "comfy_cloud", "label": "Comfy Cloud (Native)", "ready": True, "models": []}],
                    },
                ),
            ):
                standalone_mod.setup(app, mgr, router=router)
                async with TestClient(TestServer(app)) as client:
                    # 1. Status accessible in standalone mode without X-RP-Agent-Key
                    st0 = await client.get("/__rp_llm_tunnel/status")
                    self.assertEqual(st0.status, 200)
                    st0_json = await st0.json()
                    self.assertTrue(st0_json["ok"])
                    self.assertFalse(st0_json["tunnelConnected"])
                    self.assertFalse(st0_json["providersRpc"])

                    # 2. Connect remote bridge over WS without X-RP-Agent-Key
                    remote_selection = {"provider": "comfy_cloud", "model": "", "reasoning": ""}

                    async def _bridge_loop(ws_client):
                        await ws_client.send_str(
                            json.dumps(
                                {
                                    "type": "bridge_hello",
                                    "client": "test-mac-bridge",
                                    "capabilities": ["providers_rpc"],
                                }
                            )
                        )
                        async for msg in ws_client:
                            if msg.type != aiohttp.WSMsgType.TEXT:
                                break
                            frame = json.loads(msg.data)
                            ftype = frame.get("type")
                            if ftype == "providers_request":
                                await ws_client.send_str(
                                    json.dumps(
                                        {
                                            "type": "providers_response",
                                            "id": frame["id"],
                                            "data": {
                                                "ok": True,
                                                "selected": dict(remote_selection),
                                                "providers": [
                                                    {"id": "comfy_cloud", "label": "Comfy Cloud (Native)", "ready": True, "models": []},
                                                    {
                                                        "id": "antigravity",
                                                        "label": "Antigravity (agy)",
                                                        "ready": True,
                                                        "models": [{"id": "gemini-4-neon-high", "label": "Gemini 4 Neon (High)"}],
                                                    },
                                                ],
                                            },
                                        }
                                    )
                                )
                            elif ftype == "select_request":
                                remote_selection["provider"] = frame.get("provider") or "comfy_cloud"
                                remote_selection["model"] = frame.get("model") or ""
                                remote_selection["reasoning"] = frame.get("reasoning") or ""
                                await ws_client.send_str(
                                    json.dumps(
                                        {
                                            "type": "select_response",
                                            "id": frame["id"],
                                            "data": {"ok": True, "selected": dict(remote_selection)},
                                        }
                                    )
                                )

                    async with client.ws_connect("/__rp_llm_tunnel") as ws_client:
                        bridge_task = asyncio.create_task(_bridge_loop(ws_client))
                        try:
                            # Wait for bridge_hello to register providers_rpc
                            for _ in range(30):
                                if mgr.hub.supports_providers_rpc:
                                    break
                                await asyncio.sleep(0.02)
                            self.assertTrue(mgr.hub.supports_providers_rpc)

                            st1 = await client.get("/__rp_llm_tunnel/status")
                            st1_json = await st1.json()
                            self.assertTrue(st1_json["tunnelConnected"])
                            self.assertTrue(st1_json["providersRpc"])

                            # 3. GET providers delegates to remote bridge
                            r_prov = await client.get("/__rp_bridge/llm/providers")
                            self.assertEqual(r_prov.status, 200)
                            prov_json = await r_prov.json()
                            agy = next(p for p in prov_json["providers"] if p["id"] == "antigravity")
                            self.assertTrue(agy["ready"])

                            # 4. POST select delegates to remote bridge & switches passthrough=False
                            r_sel = await client.post(
                                "/__rp_bridge/llm/select",
                                json={"provider": "antigravity", "model": "gemini-4-neon-high", "reasoning": ""},
                            )
                            self.assertEqual(r_sel.status, 200)
                            sel_json = await r_sel.json()
                            self.assertEqual(sel_json["selected"]["provider"], "antigravity")
                            self.assertFalse(mgr.hub.passthrough)
                        finally:
                            await ws_client.close()
                            await bridge_task

                    # 5. After disconnect, GET providers falls back cleanly to local router
                    for _ in range(30):
                        if not mgr.hub.supports_providers_rpc:
                            break
                        await asyncio.sleep(0.02)
                    self.assertFalse(mgr.hub.supports_providers_rpc)
                    r_fallback = await client.get("/__rp_bridge/llm/providers")
                    self.assertEqual(r_fallback.status, 200)
                    fb_json = await r_fallback.json()
                    self.assertEqual([p["id"] for p in fb_json["providers"]], ["comfy_cloud"])

    @unittest.skipUnless(shutil.which("node"), "node required for guest_auth.js unit tests")
    def test_guest_auth_js_unit_suite(self):
        test_script = REPO_ROOT / "tests" / "test_guest_auth.js"
        res = subprocess.run(
            ["node", str(test_script)],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(
            res.returncode,
            0,
            msg=f"test_guest_auth.js failed:\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}",
        )

    def test_agy_should_pass_effort_flag(self):
        avail = ["gemini-4-neon-high", "gemini-4-neon-low", "gemini-pro-orchestrator-neon"]
        self.assertFalse(agy_mod._should_pass_effort_flag("gemini-pro-orchestrator-neon", "high", avail))
        self.assertFalse(agy_mod._should_pass_effort_flag("gemini-4-neon-high", "high", avail))
        self.assertTrue(agy_mod._should_pass_effort_flag("custom-non-suffixed-model", "high", []))

    async def test_agy_stream_omits_effort_and_retries_transient_errors(self):
        avail = [
            {"id": "gemini-4-neon-high", "label": "Gemini 4 Neon (High)"},
            {"id": "gemini-pro-orchestrator-neon", "label": "Orchestrator (Neon)"},
        ]
        body = {"messages": [{"role": "user", "content": "hi"}]}

        # 1. Orchestrator model with stale reasoning="high": must NOT pass --effort
        calls_no_effort: list[list[str]] = []

        async def _exec_ok(*args, **_kwargs):
            calls_no_effort.append(list(args))
            proc = mock.Mock()
            proc.returncode = 0
            proc.communicate = mock.AsyncMock(return_value=(b"OK_ORCH", b""))
            return proc

        with (
            mock.patch.dict(os.environ, {"COMFY_AGY_DISABLE_ACP": "1"}, clear=False),
            mock.patch.object(agy_mod, "resolve_agy_bin", return_value="/usr/bin/agy"),
            mock.patch.object(agy_mod, "list_agy_models", return_value=avail),
            mock.patch.object(asyncio, "create_subprocess_exec", side_effect=_exec_ok),
        ):
            chunks = [c async for c in agy_mod.stream_agy_turn(body, model="gemini-pro-orchestrator-neon", reasoning="high")]
        self.assertEqual(len(calls_no_effort), 1)
        self.assertNotIn("--effort", calls_no_effort[0])
        self.assertIn("OK_ORCH", "".join(chunks))

        # 2. If --effort fails with '--effort is not supported', strip it and retry; also retry on empty conversation id
        calls_retry: list[list[str]] = []
        responses = [
            (1, b"", b"error: --effort is not supported for model custom-model"),
            (1, b"", b"error: failed to start conversation: backend returned an empty conversation id"),
            (0, b"RECOVERED", b""),
        ]

        async def _exec_retry(*args, **_kwargs):
            calls_retry.append(list(args))
            rc, out_b, err_b = responses.pop(0)
            proc = mock.Mock()
            proc.returncode = rc
            proc.communicate = mock.AsyncMock(return_value=(out_b, err_b))
            return proc

        with (
            mock.patch.dict(os.environ, {"COMFY_AGY_DISABLE_ACP": "1"}, clear=False),
            mock.patch.object(agy_mod, "resolve_agy_bin", return_value="/usr/bin/agy"),
            mock.patch.object(agy_mod, "list_agy_models", return_value=[]),
            mock.patch.object(asyncio, "create_subprocess_exec", side_effect=_exec_retry),
            mock.patch.object(asyncio, "sleep", new=mock.AsyncMock(return_value=None)),
        ):
            chunks2 = [c async for c in agy_mod.stream_agy_turn(body, model="custom-model", reasoning="high")]
        self.assertEqual(len(calls_retry), 3)
        self.assertIn("--effort", calls_retry[0])
        self.assertNotIn("--effort", calls_retry[1])
        self.assertNotIn("--effort", calls_retry[2])
        self.assertIn("RECOVERED", "".join(chunks2))

    def test_streaming_tool_call_splitter_and_delta_prompt(self):
        splitter = sse_mod.StreamingToolCallSplitter()
        # Feed fragments splitting <comfy_tool_call> and </comfy_tool_call> across boundaries
        chunks = [
            "Checking<",
            "comfy_tool_",
            'call>{"name":"open_work',
            'flow","input":{"id":"moss.json"}}</comfy_tool_',
            'call> and <comfy_tool_call>{"name":"validate","input":{}}</comfy_tool_call> done',
        ]
        blocks = []
        for ch in chunks:
            blocks.extend(splitter.feed(ch))
        blocks.extend(splitter.flush())

        self.assertEqual(blocks[0], {"type": "text", "text": "Checking"})
        self.assertEqual(blocks[1]["type"], "tool_use")
        self.assertEqual(blocks[1]["name"], "open_workflow")
        self.assertEqual(blocks[1]["input"], {"id": "moss.json"})
        self.assertEqual(blocks[2], {"type": "text", "text": " and "})
        self.assertEqual(blocks[3]["type"], "tool_use")
        self.assertEqual(blocks[3]["name"], "validate")
        self.assertEqual(blocks[4], {"type": "text", "text": " done"})

        # Delta prompt + inline image extraction
        body = {
            "messages": [
                {"role": "user", "content": [{"type": "text", "text": "OLD_TURN"}]},
                {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "show", "input": {}}]},
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "t1",
                            "content": [
                                {"type": "text", "text": "NEW_RESULT_DATA"},
                                {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": "QUJD"}},
                            ],
                        }
                    ],
                },
            ]
        }
        delta = sse_mod.build_cli_delta_prompt(body, start_index=2)
        self.assertNotIn("OLD_TURN", delta)
        self.assertIn("NEW_RESULT_DATA", delta)
        imgs = sse_mod.extract_acp_image_blocks(body, start_index=2)
        self.assertEqual(imgs, [{"type": "image", "mimeType": "image/jpeg", "data": "QUJD"}])

        # Delta max_chars trimming keeps head, tail, and tool-call reminder
        big_delta_body = {
            "messages": [
                {"role": "user", "content": "HEAD_DELTA_" + ("M" * 2000) + "_TAIL_DELTA"},
            ]
        }
        trimmed_delta = sse_mod.build_cli_delta_prompt(big_delta_body, start_index=0, max_chars=1000)
        self.assertLessEqual(len(trimmed_delta), 1000)
        self.assertIn("HEAD_DELTA_", trimmed_delta)
        self.assertIn("_TAIL_DELTA", trimmed_delta)
        self.assertIn("<comfy_tool_call>", trimmed_delta)

        # Realistic 115KB system + 85KB tools + user message at end must fit in 150KB ACP budget and keep user message
        mgr = agy_mod._AgyAcpManager()
        heavy_tools = [
            {
                "name": f"tool_{i}",
                "description": "Detailed tool documentation " * 25,
                "input_schema": {
                    "type": "object",
                    "description": "Schema docs " * 15,
                    "properties": {f"arg_{j}": {"type": "string", "description": "desc " * 15} for j in range(10)},
                },
            }
            for i in range(40)
        ]
        heavy_body = {
            "system": "SYS_HEAD " + ("S" * 115_000) + " SYS_TAIL",
            "tools": heavy_tools,
            "messages": [
                {"role": "user", "content": "FINAL_USER_TASK_PRESERVED"},
            ],
        }
        acp_blocks = mgr._build_acp_prompt_blocks(heavy_body, matched_prefix_len=0)
        acp_text = acp_blocks[0]["text"]
        self.assertLessEqual(len(acp_text), agy_mod._ACP_MAX_PROMPT_CHARS)
        self.assertIn("[Conversation Transcript]", acp_text)
        self.assertIn("FINAL_USER_TASK_PRESERVED", acp_text)

    def test_list_agy_models_ttl_cache(self):
        with agy_mod._MODELS_CACHE_LOCK:
            agy_mod._MODELS_CACHE = None
            agy_mod._MODELS_CACHE_AT = 0.0
        fake_proc = mock.Mock(returncode=0, stdout="gemini-4-hydrogen-low\tGemini 4 Hydrogen (Low)\n", stderr="")
        with mock.patch.object(subprocess, "run", return_value=fake_proc) as run_mock:
            m1 = agy_mod.list_agy_models("/usr/bin/agy")
            m2 = agy_mod.list_agy_models("/usr/bin/agy")
            self.assertEqual(run_mock.call_count, 1)
            self.assertEqual(m1, m2)
            m3 = agy_mod.list_agy_models("/usr/bin/agy", force=True)
            self.assertEqual(run_mock.call_count, 2)
            self.assertEqual(m3[0]["id"], "gemini-4-hydrogen-low")
        with agy_mod._MODELS_CACHE_LOCK:
            agy_mod._MODELS_CACHE = None
            agy_mod._MODELS_CACHE_AT = 0.0

    async def test_agy_acp_multi_turn_reuse_cancel_and_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            log_file = tmp_path / "acp_calls.jsonl"
            fake_server = tmp_path / "fake_agy_acp.py"
            fake_server.write_text(
                f"""
import json, sys, time
log_path = {str(log_file)!r}
sessions = 0

def record(obj):
    with open(log_path, "a", encoding="utf-8") as f:
        f.write(json.dumps(obj) + "\\n")

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

while True:
    line = sys.stdin.readline()
    if not line:
        break
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    method = msg.get("method")
    rid = msg.get("id")
    params = msg.get("params") or {{}}
    record({{"method": method, "id": rid, "params": params}})
    if method == "initialize":
        send({{"jsonrpc": "2.0", "id": rid, "result": {{"protocolVersion": 1, "agentCapabilities": {{"promptCapabilities": {{"image": True}}}}}}}})
    elif method == "session/new":
        sessions += 1
        send({{"jsonrpc": "2.0", "id": rid, "result": {{"sessionId": f"sid-{{sessions}}", "models": {{"availableModels": [{{"modelId": "gemini-4-hydrogen-low", "name": "H Low"}}, {{"modelId": "gemini-pro-orchestrator-neon", "name": "Orch"}}]}}}}}})
    elif method == "session/set_model":
        send({{"jsonrpc": "2.0", "id": rid, "result": {{}}}})
    elif method == "session/set_config_option":
        send({{"jsonrpc": "2.0", "id": rid, "result": {{}}}})
    elif method == "session/close":
        send({{"jsonrpc": "2.0", "id": rid, "result": {{}}}})
    elif method == "session/prompt":
        sid = params["sessionId"]
        prompt = params["prompt"]
        txt = prompt[0]["text"]
        if "HANG_FOR_CANCEL" in txt:
            send({{"jsonrpc": "2.0", "method": "session/update", "params": {{"sessionId": sid, "update": {{"sessionUpdate": "agent_message_chunk", "content": {{"type": "text", "text": "Partial"}}}}}}}})
            while True:
                extra = sys.stdin.readline()
                if not extra:
                    break
                em = json.loads(extra)
                record({{"method": em.get("method"), "params": em.get("params")}})
                if em.get("method") == "session/cancel":
                    send({{"jsonrpc": "2.0", "id": rid, "result": {{"stopReason": "cancelled"}}}})
                    break
        elif "FULL_CONTEXT_CHECK" in txt:
            send({{"jsonrpc": "2.0", "method": "session/update", "params": {{"sessionId": sid, "update": {{"sessionUpdate": "agent_message_chunk", "content": {{"type": "text", "text": "Need <comfy_tool_call>{{\\"name\\": \\"ls_nodes\\", \\"input\\": {{}}}}</comfy_tool_call>"}}}}}}}})
            send({{"jsonrpc": "2.0", "id": rid, "result": {{"stopReason": "end_turn"}}}})
        else:
            send({{"jsonrpc": "2.0", "method": "session/update", "params": {{"sessionId": sid, "update": {{"sessionUpdate": "agent_message_chunk", "content": {{"type": "text", "text": f"ACP_OK len={{len(txt)}} imgs={{len(prompt)-1}}"}}}}}}}})
            send({{"jsonrpc": "2.0", "id": rid, "result": {{"stopReason": "end_turn"}}}})
""",
                encoding="utf-8",
            )

            orig_cmd = agy_mod._AgyAcpClient._acp_command

            def _fake_acp_cmd(self):
                return [sys.executable, "-u", str(fake_server)]

            agy_mod._update_models_cache([{"id": "gemini-4-hydrogen-low", "label": "H Low"}])
            big_filler = "X" * 130_000
            body1 = {
                "system": "SYS",
                "tools": [{"name": "ls_nodes", "description": "list", "input_schema": {"type": "object", "properties": {}}}],
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "text",
                                "text": f"FULL_CONTEXT_CHECK {big_filler}",
                                "cache_control": {"type": "ephemeral"},
                            }
                        ],
                    }
                ],
            }
            body2 = {
                **body1,
                "messages": [
                    {"role": "user", "content": [{"type": "text", "text": f"FULL_CONTEXT_CHECK {big_filler}"}]},
                    {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "ls_nodes", "input": {}}]},
                    {
                        "role": "user",
                        "content": [
                            {"type": "tool_result", "tool_use_id": "t1", "content": "NODE_42"},
                            {
                                "type": "image",
                                "source": {"type": "base64", "media_type": "image/png", "data": "QUJD"},
                                "cache_control": {"type": "ephemeral"},
                            },
                        ],
                    },
                ],
            }
            body3_new_chat = {
                **body1,
                "messages": [{"role": "user", "content": "BRAND_NEW_CHAT"}],
            }

            with (
                mock.patch.dict(os.environ, {"COMFY_AGY_DISABLE_ACP": ""}, clear=False),
                mock.patch.object(agy_mod, "resolve_agy_bin", return_value="/usr/bin/agy"),
                mock.patch.object(agy_mod._AgyAcpClient, "_acp_command", _fake_acp_cmd),
            ):
                try:
                    # Turn 1: full >130KB prompt must NOT be truncated, streams text + tool_use
                    out1 = "".join([c async for c in agy_mod.stream_agy_turn(body1, model="gemini-4-hydrogen-low")])
                    self.assertIn("ls_nodes", out1)
                    self.assertIn('"stop_reason": "tool_use"', out1)

                    # Turn 2: reuses sid-1 and sends ONLY delta + 1 inline image (NOT big_filler)
                    out2 = "".join([c async for c in agy_mod.stream_agy_turn(body2, model="gemini-4-hydrogen-low")])
                    self.assertIn("ACP_OK", out2)
                    self.assertIn("imgs=1", out2)

                    # Turn 3: new chat prefix mismatch -> creates sid-2
                    out3 = "".join([c async for c in agy_mod.stream_agy_turn(body3_new_chat, model="gemini-4-hydrogen-low")])
                    self.assertIn("ACP_OK", out3)

                    # Turn 4: cancellation mid-turn sends session/cancel
                    body_cancel = {
                        "system": "SYS",
                        "tools": [],
                        "messages": [{"role": "user", "content": "HANG_FOR_CANCEL"}],
                    }
                    agen = agy_mod.stream_agy_turn(body_cancel, model="gemini-4-hydrogen-low")
                    first_chunk = await agen.__anext__()
                    self.assertIn("message_start", first_chunk)
                    await agen.aclose()
                finally:
                    await agy_mod.shutdown_agy_acp()

            calls = [json.loads(l) for l in log_file.read_text(encoding="utf-8").splitlines() if l.strip()]
            new_calls = [c for c in calls if c["method"] == "session/new"]
            prompt_calls = [c for c in calls if c["method"] == "session/prompt"]
            cancel_calls = [c for c in calls if c["method"] == "session/cancel"]
            self.assertEqual(len(new_calls), 3)  # sid-1 (turns 1+2), sid-2 (turn 3), sid-3 (turn 4 cancel)
            self.assertEqual(prompt_calls[0]["params"]["sessionId"], "sid-1")
            self.assertGreater(len(prompt_calls[0]["params"]["prompt"][0]["text"]), 130_000)
            self.assertEqual(prompt_calls[1]["params"]["sessionId"], "sid-1")
            delta_txt = prompt_calls[1]["params"]["prompt"][0]["text"]
            self.assertIn("NODE_42", delta_txt)
            self.assertNotIn("FULL_CONTEXT_CHECK", delta_txt)
            self.assertEqual(prompt_calls[2]["params"]["sessionId"], "sid-2")
            self.assertGreaterEqual(len(cancel_calls), 1)
            self.assertIsNotNone(orig_cmd)

            # Fallback test: when ACP startup fails, falls back to _stream_agy_print_turn
            async def _fake_print(*_a, **_kw):
                yield "PRINT_FALLBACK_OK"

            with (
                mock.patch.dict(os.environ, {"COMFY_AGY_DISABLE_ACP": ""}, clear=False),
                mock.patch.object(agy_mod, "resolve_agy_bin", return_value="/usr/bin/agy"),
                mock.patch.object(agy_mod._acp_manager, "stream_turn", side_effect=agy_mod._AcpStartupError("acp down")),
                mock.patch.object(agy_mod, "_stream_agy_print_turn", side_effect=_fake_print),
            ):
                fb = [c async for c in agy_mod.stream_agy_turn(body1, model="gemini-4-hydrogen-low")]
            self.assertEqual(fb, ["PRINT_FALLBACK_OK"])

    async def test_opencode_reasoning_effort_fast_direct_and_none(self) -> None:
        cfg_mod = sys.modules["web_terminal_pkg.config"]
        lo_mod = sys.modules["web_terminal_pkg.llm_providers.local_openai"]
        oc_mod = sys.modules["web_terminal_pkg.llm_providers.opencode_cli"]

        # 1. config.sanitize_agent_llm accepts "", "none", "low", "medium", "high", "xhigh"
        for val in ("", "none", "low", "medium", "high", "xhigh"):
            self.assertEqual(
                cfg_mod.sanitize_agent_llm({"provider": "opencode", "model": "japan/qwen4", "reasoning": val})["reasoning"],
                val,
            )
        self.assertEqual(
            cfg_mod.sanitize_agent_llm({"provider": "opencode", "model": "japan/qwen4", "reasoning": "turbo"})["reasoning"],
            "",
        )

        # 2. _anthropic_to_chat_completions sets reasoning_effort for none..xhigh and omits for ""
        sample_body = {"messages": [{"role": "user", "content": "hi"}]}
        self.assertNotIn("reasoning_effort", lo_mod._anthropic_to_chat_completions(sample_body, "m", reasoning=""))
        for val in ("none", "low", "medium", "high", "xhigh"):
            p = lo_mod._anthropic_to_chat_completions(sample_body, "m", reasoning=val)
            self.assertEqual(p.get("reasoning_effort"), val)

        # 3. stream_opencode_turn resolves direct OpenAI target without spawning list_opencode_models
        fake_cfg = {
            "providers": {
                "japan": {
                    "package": "@opencode/ai/providers/openai-compatible",
                    "settings": {"baseURL": "http://127.0.0.1:8080/v1", "apiKey": "k"},
                    "models": {"qwen4": {"modelID": "qwen4-id"}},
                }
            }
        }
        seen_calls: list[tuple[str, str, dict]] = []

        async def _fake_direct(body, target, *, selected_model, reasoning=""):
            payload = lo_mod._anthropic_to_chat_completions(body, target["model"], reasoning=reasoning)
            seen_calls.append((selected_model, reasoning, payload))
            yield "OK"

        with (
            mock.patch.object(oc_mod, "_load_opencode_config", return_value=(fake_cfg, Path("/tmp"))),
            mock.patch.object(oc_mod, "list_opencode_models", side_effect=AssertionError("should not spawn CLI")),
            mock.patch.object(oc_mod, "_stream_direct_openai_turn", side_effect=_fake_direct),
        ):
            for level in ("low", "none", ""):
                out = [c async for c in oc_mod.stream_opencode_turn(sample_body, model="japan/qwen4", reasoning=level)]
                self.assertEqual(out, ["OK"])

        self.assertEqual(len(seen_calls), 3)
        self.assertEqual(seen_calls[0][1], "low")
        self.assertEqual(seen_calls[0][2].get("reasoning_effort"), "low")
        self.assertEqual(seen_calls[1][1], "none")
        self.assertEqual(seen_calls[1][2].get("reasoning_effort"), "none")
        self.assertEqual(seen_calls[2][1], "")
        self.assertNotIn("reasoning_effort", seen_calls[2][2])

        # 4. JS selector exposes Off ("none") via unified UNIVERSAL_EFFORT_TIERS
        js_src = (REPO_ROOT / "web_assets" / "agent_model_selector.js").read_text(encoding="utf-8")
        self.assertIn('none: "Off"', js_src)
        self.assertIn("UNIVERSAL_EFFORT_TIERS", js_src)
        self.assertNotIn("OPENAI_EFFORT_PROVIDERS", js_src)
        self.assertIn("opencode: true", js_src)
        self.assertIn('["", "none", "low", "medium", "high", "xhigh"]', js_src)

    async def test_universal_reasoning_effort_fallbacks_and_selector(self) -> None:
        lo_mod = sys.modules["web_terminal_pkg.llm_providers.local_openai"]
        oc_mod = sys.modules["web_terminal_pkg.llm_providers.opencode_cli"]
        codex_mod = sys.modules["web_terminal_pkg.llm_providers.codex_oauth"]
        claude_mod = sys.modules["web_terminal_pkg.llm_providers.claude_cli"]

        # 1. is_reasoning_param_error matching
        self.assertTrue(lo_mod.is_reasoning_param_error("Unknown field: reasoning_effort"))
        self.assertTrue(lo_mod.is_reasoning_param_error("Unsupported value for reasoning.effort"))
        self.assertTrue(lo_mod.is_reasoning_param_error("invalid parameter: effort"))
        self.assertFalse(lo_mod.is_reasoning_param_error("Unauthorized: invalid API key"))
        self.assertFalse(lo_mod.is_reasoning_param_error("Rate limit exceeded (429)"))
        self.assertFalse(lo_mod.is_reasoning_param_error("Internal server error 500"))

        class _FakeResp:
            def __init__(self, status: int, body: bytes) -> None:
                self.status = status
                self._body = body
                self.content = self

            async def text(self) -> str:
                return self._body.decode("utf-8", errors="replace")

            async def iter_any(self):
                if self._body:
                    yield self._body

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_a):
                return False

        class _FakeSession:
            def __init__(self, responses: list[_FakeResp], seen: list[dict]) -> None:
                self._responses = list(responses)
                self._seen = seen

            def post(self, _url: str, json: dict | None = None, **_kw):
                self._seen.append(dict(json or {}))
                return self._responses.pop(0)

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_a):
                return False

        sample_body = {"messages": [{"role": "user", "content": "hi"}]}

        # 2. _stream_direct_openai_turn retries without reasoning_effort on 400
        seen_oai: list[dict] = []
        oai_sse = (
            b'data: {"choices":[{"delta":{"content":"HELLO"}}]}\n\n'
            b"data: [DONE]\n\n"
        )
        oai_resps = [
            _FakeResp(400, b'{"error":{"message":"Unknown field: reasoning_effort"}}'),
            _FakeResp(200, oai_sse),
        ]
        with mock.patch.object(
            oc_mod.aiohttp, "ClientSession", return_value=_FakeSession(oai_resps, seen_oai)
        ):
            out = [
                c
                async for c in oc_mod._stream_direct_openai_turn(
                    sample_body,
                    {"base_url": "http://127.0.0.1:9/v1", "model": "m", "api_key": "", "headers": {}},
                    selected_model="prov/m",
                    reasoning="low",
                )
            ]
        self.assertIn("HELLO", "".join(out))
        self.assertEqual(len(seen_oai), 2)
        self.assertEqual(seen_oai[0].get("reasoning_effort"), "low")
        self.assertNotIn("reasoning_effort", seen_oai[1])

        # 3. opencode CLI path passes model#variant and retries plain model on failure
        seen_oc_cmds: list[list[str]] = []

        async def _fake_oc_run(args, _cwd, _env):
            seen_oc_cmds.append(list(args))
            if len(seen_oc_cmds) == 1:
                return 1, [], "unknown variant"
            return 0, ["CLI_OK"], ""

        with (
            mock.patch.object(oc_mod, "_load_opencode_config", return_value=({}, None)),
            mock.patch.object(oc_mod, "resolve_opencode_bin", return_value="/usr/bin/opencode"),
            mock.patch.object(oc_mod, "list_opencode_models", return_value=[{"id": "opencode/big-pickle", "label": "BP"}]),
            mock.patch.object(oc_mod, "_run_opencode_cli_once", side_effect=_fake_oc_run),
        ):
            oc_out = [
                c async for c in oc_mod.stream_opencode_turn(sample_body, model="opencode/big-pickle", reasoning="low")
            ]
        self.assertIn("CLI_OK", "".join(oc_out))
        self.assertEqual(len(seen_oc_cmds), 2)
        self.assertIn("opencode/big-pickle#low", seen_oc_cmds[0])
        self.assertIn("opencode/big-pickle", seen_oc_cmds[1])
        self.assertNotIn("opencode/big-pickle#low", seen_oc_cmds[1])

        # 4. codex_oauth supports "none" and retries without reasoning on 400
        codex_payload = codex_mod._anthropic_to_responses_payload(sample_body, "gpt-5.6-luna", reasoning="none")
        self.assertEqual(codex_payload.get("reasoning"), {"effort": "none"})
        seen_codex: list[dict] = []
        codex_sse = (
            b'event: response.output_text.delta\n'
            b'data: {"type":"response.output_text.delta","delta":"CDX_OK"}\n\n'
        )
        codex_resps = [
            _FakeResp(400, b'{"error":"Unsupported value for reasoning.effort"}'),
            _FakeResp(200, codex_sse),
        ]
        with (
            mock.patch.object(codex_mod, "resolve_codex_credentials", new=mock.AsyncMock(return_value=("tok", "acc"))),
            mock.patch.object(codex_mod.aiohttp, "ClientSession", return_value=_FakeSession(codex_resps, seen_codex)),
        ):
            cdx_out = [
                c async for c in codex_mod.stream_codex_turn(sample_body, model="gpt-5.6-luna", reasoning="none")
            ]
        self.assertIn("CDX_OK", "".join(cdx_out))
        self.assertEqual(len(seen_codex), 2)
        self.assertEqual(seen_codex[0].get("reasoning"), {"effort": "none"})
        self.assertNotIn("reasoning", seen_codex[1])

        # 5. claude_cli maps xhigh -> --effort max, omits for none, retries without --effort
        seen_claude_cmds: list[list[str]] = []

        async def _fake_claude_run(args, _cwd, _env, stdin_payload=None):
            seen_claude_cmds.append(list(args))
            if "--effort" in args and len(seen_claude_cmds) == 1:
                return 1, [], "error: unknown option '--effort'"
            return 0, ["CLAUDE_OK"], ""

        with (
            mock.patch.object(claude_mod, "resolve_claude_bin", return_value="/usr/bin/claude"),
            mock.patch.object(claude_mod, "_run_claude_once", side_effect=_fake_claude_run),
        ):
            cl_out1 = [c async for c in claude_mod.stream_claude_turn(sample_body, model="sonnet", reasoning="xhigh")]
            cl_out2 = [c async for c in claude_mod.stream_claude_turn(sample_body, model="sonnet", reasoning="none")]
        self.assertIn("CLAUDE_OK", "".join(cl_out1))
        self.assertIn("CLAUDE_OK", "".join(cl_out2))
        self.assertEqual(seen_claude_cmds[0][-2:], ["--effort", "max"])
        self.assertNotIn("--effort", seen_claude_cmds[1])
        self.assertNotIn("--effort", seen_claude_cmds[2])

        # 6. JS selector renders .rp-ctl-tier badge and uses unified UNIVERSAL_EFFORT_TIERS
        js_src = (REPO_ROOT / "web_assets" / "agent_model_selector.js").read_text(encoding="utf-8")
        self.assertIn("UNIVERSAL_EFFORT_TIERS", js_src)
        self.assertNotIn("OPENAI_EFFORT_PROVIDERS", js_src)
        self.assertIn("rp-ctl-tier", js_src)

    async def test_standalone_cloud_proxy_allowlist_and_forwarding(self) -> None:
        standalone_mod = sys.modules["web_terminal_pkg.standalone_agent"]
        router_mod = sys.modules["web_terminal_pkg.llm_providers.router"]
        tunnel_mod = sys.modules["web_terminal_pkg.pod_agent_tunnel"]

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "cfg.json"
            router = router_mod.LLMRouter(config_path=cfg_path)
            app = web.Application()
            mgr = tunnel_mod.PodAgentTunnelManager(
                agent_dir=Path(tmp) / "agent",
                cert_dir=Path(tmp) / "certs",
                local_port=8188,
            )
            standalone_mod.setup(app, mgr, router=router, enabled=True)

            captured: list[dict] = []

            class _FakeUpstreamResp:
                status = 200
                reason = "OK"
                headers = {"Content-Type": "application/json", "Content-Encoding": "gzip", "X-Upstream": "ok"}

                async def read(self) -> bytes:
                    return b'{"key":"Comfy.AgentPanel.ConsentAccepted","value":true}'

                async def __aenter__(self):
                    return self

                async def __aexit__(self, *_a):
                    return False

            class _FakeProxySession:
                def __init__(self, **_kw) -> None:
                    pass

                def request(self, method: str, url: str, headers=None, data=None, allow_redirects=True):
                    captured.append(
                        {
                            "method": method,
                            "url": url,
                            "headers": dict(headers or {}),
                            "data": data,
                            "allow_redirects": allow_redirects,
                        }
                    )
                    return _FakeUpstreamResp()

                async def __aenter__(self):
                    return self

                async def __aexit__(self, *_a):
                    return False

            async with TestClient(TestServer(app)) as client:
                # 1. Disallowed host -> 403
                r_bad_host = await client.get("/__rp_bridge/cloud_proxy/evil.com/api/user")
                self.assertEqual(r_bad_host.status, 403)

                # 2. Path traversal / forbidden chars -> 400 (raw wire %2e%2e bypasses yarl client normalization)
                r_at = await client.get("/__rp_bridge/cloud_proxy/api.comfy.org/api/@bad")
                self.assertEqual(r_at.status, 400)
                reader, writer = await asyncio.open_connection(client.server.host, client.server.port)
                writer.write(
                    b"GET /__rp_bridge/cloud_proxy/api.comfy.org/api/%2e%2e/secret HTTP/1.1\r\n"
                    b"Host: 127.0.0.1\r\nConnection: close\r\n\r\n"
                )
                await writer.drain()
                raw_resp = await reader.read(4096)
                writer.close()
                await writer.wait_closed()
                self.assertTrue(raw_resp.startswith(b"HTTP/1.1 400 "), raw_resp[:80])

                # 3. Forwarded header -> 403
                r_fwd = await client.get(
                    "/__rp_bridge/cloud_proxy/api.comfy.org/api/global-settings/Comfy.AgentPanel.ConsentAccepted",
                    headers={"X-Forwarded-For": "203.0.113.10"},
                )
                self.assertEqual(r_fwd.status, 403)

                # 4. Allowed host forwards auth headers without Origin/Host, allow_redirects=False
                with mock.patch.object(standalone_mod.aiohttp, "ClientSession", _FakeProxySession):
                    r_ok = await client.get(
                        "/__rp_bridge/cloud_proxy/api.comfy.org/api/global-settings/Comfy.AgentPanel.ConsentAccepted?foo=1",
                        headers={
                            "Authorization": "Bearer real-jwt",
                            "X-API-KEY": "comfyui-real-key",
                            "Origin": "http://100.79.42.120:8188",
                        },
                    )
                self.assertEqual(r_ok.status, 200)
                self.assertEqual((await r_ok.json())["value"], True)
                self.assertEqual(r_ok.headers.get("X-Upstream"), "ok")
                self.assertIsNone(r_ok.headers.get("Content-Encoding"))
                self.assertEqual(len(captured), 1)
                req = captured[0]
                self.assertEqual(
                    req["url"],
                    "https://api.comfy.org/api/global-settings/Comfy.AgentPanel.ConsentAccepted?foo=1",
                )
                self.assertFalse(req["allow_redirects"])
                lower_hdrs = {k.lower(): v for k, v in req["headers"].items()}
                self.assertEqual(lower_hdrs.get("authorization"), "Bearer real-jwt")
                self.assertEqual(lower_hdrs.get("x-api-key"), "comfyui-real-key")
                self.assertNotIn("origin", lower_hdrs)
                self.assertNotIn("host", lower_hdrs)


class TestSubprocessEnvScrubbing(unittest.TestCase):
    def test_build_clean_subprocess_env_scrubs_ag_ls_proxy(self):
        with mock.patch.dict(
            os.environ,
            {
                "AG_LS_PROXY": "http://127.0.0.1:53129",
                "ANTHROPIC_API_KEY": "sk-ant-secret",
            },
            clear=False,
        ):
            env = sse_mod.build_clean_subprocess_env()
            self.assertNotIn("AG_LS_PROXY", env)
            self.assertNotIn("ANTHROPIC_API_KEY", env)


class TestMITMRegistryPassthrough(unittest.IsolatedAsyncioTestCase):
    async def test_api_comfy_org_registry_paths_pass_through(self):
        class _FakeWriter:
            def __init__(self):
                self.buf = bytearray()

            def write(self, data: bytes) -> None:
                self.buf.extend(data)

            async def drain(self) -> None:
                return None

        calls: list[tuple[str, str, str]] = []

        def _fake_registry_fetcher(host: str, method: str, path_qs: str, _hdrs: dict, _body: bytes):
            calls.append((host, method, path_qs))
            if path_qs.startswith("/nodes/missing"):
                return 404, "Not Found", "application/json", b'{"message":"Pack not found"}'
            return 200, "OK", "application/json", b'{"nodes":[{"id":"demo"}]}'

        with tempfile.TemporaryDirectory() as tmp:
            hub = tunnel_mod.TunnelHub()
            proxy = tunnel_mod.CloudMITMProxy(
                hub,
                Path(tmp) / "certs",
                upstream_registry_fetcher=_fake_registry_fetcher,
            )

            # 1. GET /nodes?limit=1 -> forwarded upstream (200)
            w1 = _FakeWriter()
            closed1 = await proxy._dispatch_cloud_http(
                w1, "api.comfy.org", "GET", "/nodes?limit=1", {}, b"", True
            )
            self.assertTrue(closed1)
            self.assertIn(b"HTTP/1.1 200 OK\r\n", w1.buf)
            self.assertIn(b'{"nodes":[{"id":"demo"}]}', w1.buf)

            # 2. GET /nodes/missing -> real 404 forwarded upstream
            w2 = _FakeWriter()
            await proxy._dispatch_cloud_http(
                w2, "api.comfy.org", "GET", "/nodes/missing", {}, b"", True
            )
            self.assertIn(b"HTTP/1.1 404 Not Found\r\n", w2.buf)
            self.assertIn(b"Pack not found", w2.buf)

            # 3. GET /api/user -> still returns resolved user profile without calling registry fetcher
            w3 = _FakeWriter()
            await proxy._dispatch_cloud_http(
                w3, "api.comfy.org", "GET", "/api/user", {}, b"", True
            )
            self.assertIn(b"HTTP/1.1 200 OK\r\n", w3.buf)
            self.assertIn(b'"local-user"', w3.buf)

            # 4. POST /telemetry -> still returns {} without calling registry fetcher
            w4 = _FakeWriter()
            await proxy._dispatch_cloud_http(
                w4, "api.comfy.org", "POST", "/telemetry", {}, b"{}", True
            )
            self.assertIn(b"HTTP/1.1 200 OK\r\n", w4.buf)
            self.assertTrue(bytes(w4.buf).endswith(b"\r\n\r\n{}"))

            self.assertEqual(
                calls,
                [
                    ("api.comfy.org", "GET", "/nodes?limit=1"),
                    ("api.comfy.org", "GET", "/nodes/missing"),
                ],
            )


class TestToolCallLoopBreaker(unittest.IsolatedAsyncioTestCase):
    def test_emitter_allows_distinct_calls_and_breaks_duplicates_and_ceiling(self):
        # 1. 15 distinct show_node calls pass cleanly
        em_ok = sse_mod.AnthropicStreamEmitter(model="test")
        for i in range(15):
            evs = em_ok.emit_tool_use_complete("show_node", {"class_name": f"Node_{i}"})
            self.assertTrue(any("content_block_start" in e for e in evs))
        self.assertFalse(em_ok.loop_broken)
        self.assertEqual(em_ok.tool_call_count, 15)

        # 2. 3 identical calls pass; 4th (even with reordered keys) breaks loop and suppresses subsequent output
        em_dup = sse_mod.AnthropicStreamEmitter(model="test")
        for _ in range(3):
            evs = em_dup.emit_tool_use_complete("show_node", {"a": 1, "b": 2})
            self.assertTrue(any("content_block_start" in e for e in evs))
        self.assertFalse(em_dup.loop_broken)

        evs4 = em_dup.emit_tool_use_complete("show_node", {"b": 2, "a": 1})
        self.assertEqual(evs4, [])
        self.assertTrue(em_dup.loop_broken)
        self.assertIn("show_node", em_dup.loop_break_reason or "")
        self.assertEqual(em_dup.emit_text_delta("ignored after loop break"), [])
        self.assertEqual(em_dup.emit_tool_use_complete("other_tool", {"x": 1}), [])

        fin = "".join(em_dup.finish())
        self.assertIn('"stop_reason": "tool_use"', fin)
        self.assertIn("event: message_stop", fin)

        # 3. Total ceiling trips on the 65th distinct call
        em_ceil = sse_mod.AnthropicStreamEmitter(model="test")
        for i in range(64):
            evs = em_ceil.emit_tool_use_complete("show_node", {"idx": i})
            self.assertTrue(any("content_block_start" in e for e in evs))
        self.assertFalse(em_ceil.loop_broken)
        evs65 = em_ceil.emit_tool_use_complete("show_node", {"idx": 64})
        self.assertEqual(evs65, [])
        self.assertTrue(em_ceil.loop_broken)
        self.assertIn("ceiling", em_ceil.loop_break_reason or "")
        self.assertIn("event: message_stop", "".join(em_ceil.finish()))

    async def test_agy_acp_cancels_and_evicts_session_on_tool_call_loop(self):
        class _FakeLoopClient:
            def __init__(self):
                self._workdir = None
                self.queues: dict[str, asyncio.Queue] = {}
                self.notifications: list[tuple[str, dict]] = []
                self.prompt_cancelled = False

            def register_turn_queue(self, session_id: str) -> asyncio.Queue:
                q: asyncio.Queue = asyncio.Queue()
                self.queues[session_id] = q
                return q

            def unregister_turn_queue(self, session_id: str) -> None:
                self.queues.pop(session_id, None)

            async def notify(self, method: str, params: dict) -> None:
                self.notifications.append((method, params))

            async def request(self, method: str, params: dict, timeout: float = 30.0):
                if method == "session/new":
                    return {"sessionId": "sess-loop-1", "models": {"availableModels": []}}
                if method == "session/set_model":
                    return {}
                if method == "session/prompt":
                    sid = params["sessionId"]
                    q = self.queues[sid]
                    repeated = (
                        '<comfy_tool_call>{"name":"show_node","input":{"class_name":"TARAH3FitVideo"}}</comfy_tool_call>'
                    )
                    for _ in range(20):
                        q.put_nowait(
                            {
                                "update": {
                                    "sessionUpdate": "agent_message_chunk",
                                    "content": {"type": "text", "text": repeated},
                                }
                            }
                        )
                    try:
                        await asyncio.sleep(30.0)
                    except asyncio.CancelledError:
                        self.prompt_cancelled = True
                        raise
                return {}

        mgr = agy_mod._AgyAcpManager()
        fake = _FakeLoopClient()
        with (
            mock.patch.object(mgr, "_ensure_client", new=mock.AsyncMock(return_value=fake)),
            mock.patch.object(mgr, "_apply_model_and_effort", new=mock.AsyncMock(return_value=None)),
        ):
            body = {"messages": [{"role": "user", "content": "fix workflow"}]}
            events = [
                ev
                async for ev in mgr.stream_turn(body, exe="/usr/bin/agy", model="gemini-helium-high", reasoning="high")
            ]

        joined = "".join(events)
        self.assertEqual(joined.count('"type": "tool_use"'), 3)
        self.assertIn('"stop_reason": "tool_use"', joined)
        self.assertIn("event: message_stop", joined)
        self.assertTrue(fake.prompt_cancelled)
        self.assertIn(("session/cancel", {"sessionId": "sess-loop-1"}), fake.notifications)
        self.assertNotIn("sess-loop-1", mgr._sessions)

    async def test_codex_and_local_openai_sse_stop_on_repeated_tool_calls(self):
        # Codex Responses SSE stream with 6 identical function_call items
        codex_lines: list[bytes] = []
        for i in range(6):
            added = {
                "type": "response.output_item.added",
                "item": {"id": f"fc_{i}", "call_id": f"call_{i}", "type": "function_call", "name": "show_node"},
            }
            delta = {"type": "response.function_call_arguments.delta", "delta": '{"class_name":"Foo"}'}
            done = {
                "type": "response.output_item.done",
                "item": {
                    "id": f"fc_{i}",
                    "call_id": f"call_{i}",
                    "type": "function_call",
                    "name": "show_node",
                    "arguments": '{"class_name":"Foo"}',
                },
            }
            for obj in (added, delta, done):
                codex_lines.append(f"data: {json.dumps(obj)}\n\n".encode("utf-8"))

        async def _iter_codex():
            for chunk in codex_lines:
                for ln in chunk.splitlines(keepends=True):
                    yield ln

        codex_out = "".join([ev async for ev in codex_mod.translate_codex_sse_lines(_iter_codex(), model="gpt-5.5")])
        self.assertEqual(codex_out.count('"type": "tool_use"'), 4)  # 4th is detected on item.done
        self.assertIn('"stop_reason": "tool_use"', codex_out)
        self.assertIn("event: message_stop", codex_out)

        # OpenAI /v1/chat/completions SSE stream with 8 identical tool calls
        oai_lines: list[bytes] = []
        for i in range(8):
            chunk = {
                "choices": [
                    {
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": i,
                                    "id": f"call_{i}",
                                    "function": {"name": "show_node", "arguments": '{"class_name":"Foo"}'},
                                }
                            ]
                        }
                    }
                ]
            }
            oai_lines.append(f"data: {json.dumps(chunk)}\n\n".encode("utf-8"))
        oai_lines.append(b"data: [DONE]\n\n")

        async def _iter_oai():
            for ln in oai_lines:
                yield ln

        oai_out = "".join(
            [ev async for ev in local_openai_mod.translate_openai_sse_lines(_iter_oai(), model="qwen3")]
        )
        self.assertEqual(oai_out.count('"type": "tool_use"'), 3)
        self.assertIn('"stop_reason": "tool_use"', oai_out)
        self.assertIn("event: message_stop", oai_out)


if __name__ == "__main__":
    unittest.main()
