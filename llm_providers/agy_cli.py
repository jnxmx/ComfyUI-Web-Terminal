"""Antigravity (`agy`) CLI subscription backend using persistent `agy acp` sessions."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator, Optional

from .anthropic_sse import (
    AnthropicStreamEmitter,
    StreamingToolCallSplitter,
    build_clean_subprocess_env,
    build_cli_delta_prompt,
    build_cli_prompt,
    extract_acp_image_blocks,
    extract_system_text,
    parse_cli_tool_calls,
    stage_turn_images,
)

logger = logging.getLogger("ComfyUI-Web-Terminal.agy_cli")

DEFAULT_AGY_MODELS: list[dict[str, str]] = [
    {"id": "gemini-4-neon-medium", "label": "Gemini 4 Neon (Medium)"},
    {"id": "gemini-4-neon-high", "label": "Gemini 4 Neon (High)"},
    {"id": "claude-opus-5-5-high", "label": "Claude Opus 5.5 (High)"},
]
_TIER_SUFFIXES = ("-low", "-medium", "-high", "-xhigh")
_EFFORT_VALUES = frozenset({"low", "medium", "high", "xhigh"})
_ACP_THOUGHT_VALUES = frozenset({"low", "medium", "high"})

_MODELS_CACHE_TTL_S = 300.0
_MODELS_CACHE_LOCK = threading.Lock()
_MODELS_CACHE: Optional[list[dict[str, str]]] = None
_MODELS_CACHE_AT: float = 0.0

_ACP_MAX_LINE_BYTES = 16 * 1024 * 1024
_ACP_MAX_PROMPT_CHARS = 140_000
_ACP_MAX_PROMPT_UTF8_BYTES = 170_000
_ACP_INIT_TIMEOUT_S = 20.0
_ACP_SESSION_TIMEOUT_S = 30.0
_ACP_TURN_TIMEOUT_S = 600.0
_ACP_MAX_SESSIONS = 8
_ACP_IDLE_TTL_S = 1800.0


def resolve_agy_bin() -> Optional[str]:
    clean_path = build_clean_subprocess_env().get("PATH")
    found = shutil.which("agy", path=clean_path)
    if found:
        return found
    for candidate in (
        Path.home() / ".local" / "bin" / "agy",
        Path.home() / ".local" / "bin" / "agy.exe",
        Path.home() / ".local" / "bin" / "agy.cmd",
    ):
        if candidate.is_file():
            return str(candidate)
    return None


def _update_models_cache(models: list[dict[str, str]]) -> None:
    global _MODELS_CACHE, _MODELS_CACHE_AT
    clean = [
        {"id": str(m["id"]).strip(), "label": str(m.get("label") or m["id"]).strip()}
        for m in models
        if isinstance(m, dict) and str(m.get("id") or "").strip()
    ]
    if not clean:
        return
    with _MODELS_CACHE_LOCK:
        _MODELS_CACHE = clean
        _MODELS_CACHE_AT = time.monotonic()


def list_agy_models(agy_bin: Optional[str] = None, *, force: bool = False) -> list[dict[str, str]]:
    if not force:
        with _MODELS_CACHE_LOCK:
            if _MODELS_CACHE is not None and (time.monotonic() - _MODELS_CACHE_AT) < _MODELS_CACHE_TTL_S:
                return list(_MODELS_CACHE)

    exe = agy_bin or resolve_agy_bin()
    if not exe:
        return list(DEFAULT_AGY_MODELS)
    try:
        proc = subprocess.run(
            [exe, "models"],
            capture_output=True,
            text=True,
            timeout=8,
            env=build_clean_subprocess_env(),
        )
        if proc.returncode == 0 and proc.stdout:
            models: list[dict[str, str]] = []
            for line in proc.stdout.splitlines():
                raw = line.strip()
                if not raw or raw.lower().startswith("fetching "):
                    continue
                if "\t" in raw:
                    mid, label = raw.split("\t", 1)
                else:
                    parts = raw.split(None, 1)
                    mid = parts[0]
                    label = parts[1] if len(parts) > 1 else mid
                if mid.strip():
                    models.append({"id": mid.strip(), "label": label.strip() or mid.strip()})
            if models:
                _update_models_cache(models)
                return models
    except Exception:
        pass
    with _MODELS_CACHE_LOCK:
        if _MODELS_CACHE is not None:
            return list(_MODELS_CACHE)
    return list(DEFAULT_AGY_MODELS)


def probe_agy_readiness() -> dict[str, Any]:
    exe = resolve_agy_bin()
    return {
        "id": "antigravity",
        "label": "Antigravity (agy)",
        "ready": exe is not None,
        "reason": "Ready (agy subscription)" if exe else "`agy` CLI not found",
        "models": list_agy_models(exe) if exe else list(DEFAULT_AGY_MODELS),
    }


def _apply_reasoning_variant(model_id: str, reasoning: str, available_ids: list[str]) -> str:
    """Resolve suffix-encoded reasoning variant (e.g. -low/-medium/-high/-xhigh) when available."""
    if not reasoning or not model_id:
        return model_id
    base = model_id
    for suffix in _TIER_SUFFIXES:
        if base.endswith(suffix):
            base = base[: -len(suffix)]
            break
    candidate = f"{base}-{reasoning}"
    if candidate in available_ids:
        return candidate
    return model_id


def _should_pass_effort_flag(
    selected_model: str,
    reasoning: str,
    available_ids: list[str],
) -> bool:
    """Return True only when --effort should be passed separately from --model."""
    if reasoning not in _EFFORT_VALUES:
        return False
    if any(selected_model.endswith(suffix) for suffix in _TIER_SUFFIXES):
        return False
    if available_ids and not any(f"{selected_model}{suffix}" in available_ids for suffix in _TIER_SUFFIXES):
        return False
    return True


def _strip_effort_flag(args: list[str]) -> list[str]:
    """Return a copy of args without any `--effort <val>` pair."""
    out: list[str] = []
    skip_next = False
    for item in args:
        if skip_next:
            skip_next = False
            continue
        if item == "--effort":
            skip_next = True
            continue
        out.append(item)
    return out


def _hash_json(obj: Any) -> str:
    encoded = json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _strip_volatile_cache_fields(obj: Any) -> Any:
    """Recursively drop volatile Anthropic cache_control metadata before hashing."""
    if isinstance(obj, dict):
        return {k: _strip_volatile_cache_fields(v) for k, v in obj.items() if k != "cache_control"}
    if isinstance(obj, list):
        return [_strip_volatile_cache_fields(item) for item in obj]
    return obj


def _message_skeleton_hash(normalized_msg: Any) -> str:
    """Hash a tool_result-only user message by its tool_use_ids so older result compaction preserves session reuse."""
    if isinstance(normalized_msg, dict) and normalized_msg.get("role") == "user":
        content = normalized_msg.get("content")
        if (
            isinstance(content, list)
            and content
            and all(isinstance(item, dict) and item.get("type") == "tool_result" for item in content)
        ):
            return _hash_json(
                {
                    "role": "user",
                    "tool_result_ids": [str(item.get("tool_use_id") or "") for item in content],
                }
            )
    return _hash_json(normalized_msg)


def _fingerprint_turn(body: dict[str, Any]) -> tuple[str, list[str], list[str]]:
    norm_tools = _strip_volatile_cache_fields(body.get("tools") or [])
    context_hash = _hash_json(
        {
            "system": extract_system_text(body),
            "tools": norm_tools,
        }
    )
    messages = body.get("messages") or []
    msg_hashes: list[str] = []
    msg_skeletons: list[str] = []
    for msg in messages:
        norm_msg = _strip_volatile_cache_fields(msg)
        msg_hashes.append(_hash_json(norm_msg))
        msg_skeletons.append(_message_skeleton_hash(norm_msg))
    return context_hash, msg_hashes, msg_skeletons


def _is_non_fallback_llm_error(message: str) -> bool:
    low = message.lower()
    return any(
        needle in low
        for needle in (
            "resource_exhausted",
            "quota",
            "429",
            "auth",
            "login",
            "sign in",
            "unauthorized",
            "permission",
            "invalid model",
        )
    )


class _AcpStartupError(RuntimeError):
    """Raised when `agy acp` fails to spawn or complete protocol initialization."""


class _AcpRpcError(RuntimeError):
    """JSON-RPC error returned by `agy acp`."""


def _pick_permission_outcome(params: dict[str, Any]) -> dict[str, Any]:
    options = params.get("options")
    if isinstance(options, list):
        for preferred_kind in ("allow_always", "allow_once"):
            for opt in options:
                if isinstance(opt, dict) and opt.get("kind") == preferred_kind and opt.get("optionId"):
                    return {"outcome": {"outcome": "selected", "optionId": opt["optionId"]}}
        for opt in options:
            if isinstance(opt, dict) and opt.get("optionId"):
                return {"outcome": {"outcome": "selected", "optionId": opt["optionId"]}}
    return {"outcome": {"outcome": "cancelled"}}


class _AgyAcpClient:
    """Async JSON-RPC 2.0 stdio client for a persistent `agy acp` child process."""

    def __init__(self, exe: str) -> None:
        self.exe = exe
        self._proc: Optional[asyncio.subprocess.Process] = None
        self._workdir: Optional[Path] = None
        self._reader_task: Optional[asyncio.Task[None]] = None
        self._stderr_task: Optional[asyncio.Task[None]] = None
        self._stderr_tail: list[str] = []
        self._next_id = 0
        self._pending: dict[int, asyncio.Future[Any]] = {}
        self._session_queues: dict[str, asyncio.Queue[dict[str, Any]]] = {}
        self._write_lock = asyncio.Lock()
        self._closed = False
        self.agent_capabilities: dict[str, Any] = {}

    @property
    def is_alive(self) -> bool:
        return (
            not self._closed
            and self._proc is not None
            and self._proc.returncode is None
            and self._proc.stdin is not None
            and not self._proc.stdin.is_closing()
        )

    def _acp_command(self) -> list[str]:
        return [
            self.exe,
            "acp",
            "--dangerously-skip-permissions",
            "--include-default-customizations=false",
        ]

    async def start(self) -> None:
        if self.is_alive:
            return
        self._workdir = Path(tempfile.mkdtemp(prefix="rp-agy-acp-"))
        cmd = self._acp_command()
        try:
            self._proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=str(self._workdir),
                env=build_clean_subprocess_env(),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=_ACP_MAX_LINE_BYTES,
            )
        except Exception as exc:
            await self.close()
            raise _AcpStartupError(f"Failed to start `{self.exe} acp`: {exc}") from exc

        self._closed = False
        self._reader_task = asyncio.create_task(self._reader_loop(), name="agy-acp-reader")
        self._stderr_task = asyncio.create_task(self._stderr_loop(), name="agy-acp-stderr")

        try:
            init_res = await self.request(
                "initialize",
                {
                    "protocolVersion": 1,
                    "clientInfo": {"name": "ComfyUI-Web-Terminal", "version": "1.0.0"},
                },
                timeout=_ACP_INIT_TIMEOUT_S,
            )
            if isinstance(init_res, dict):
                caps = init_res.get("agentCapabilities")
                if isinstance(caps, dict):
                    self.agent_capabilities = caps
        except Exception as exc:
            stderr_msg = self.stderr_summary()
            await self.close()
            detail = f"{exc} ({stderr_msg})" if stderr_msg else str(exc)
            raise _AcpStartupError(f"agy acp initialize failed: {detail}") from exc

    def stderr_summary(self) -> str:
        return " ".join(self._stderr_tail[-4:]).strip()

    async def _stderr_loop(self) -> None:
        proc = self._proc
        if proc is None or proc.stderr is None:
            return
        try:
            while True:
                line = await proc.stderr.readline()
                if not line:
                    break
                text = line.decode("utf-8", errors="replace").strip()
                if text:
                    self._stderr_tail.append(text)
                    if len(self._stderr_tail) > 20:
                        self._stderr_tail = self._stderr_tail[-20:]
        except asyncio.CancelledError:
            raise
        except Exception:
            pass

    async def _write_message(self, payload: dict[str, Any]) -> None:
        proc = self._proc
        if not self.is_alive or proc is None or proc.stdin is None:
            raise RuntimeError("agy acp process is not running")
        raw = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        async with self._write_lock:
            if not self.is_alive or proc.stdin is None:
                raise RuntimeError("agy acp stdin closed")
            proc.stdin.write(raw)
            await proc.stdin.drain()

    async def _handle_server_request(self, msg: dict[str, Any]) -> None:
        req_id = msg.get("id")
        method = str(msg.get("method") or "")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        if method == "session/request_permission":
            resp: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "result": _pick_permission_outcome(params)}
        else:
            resp = {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Method not implemented: {method}"},
            }
        with contextlib.suppress(Exception):
            await self._write_message(resp)

    async def _reader_loop(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        close_reason = "agy acp stdout closed"
        try:
            while True:
                line = await proc.stdout.readline()
                if not line:
                    break
                text = line.decode("utf-8", errors="replace").strip()
                if not text:
                    continue
                try:
                    msg = json.loads(text)
                except ValueError:
                    continue
                if not isinstance(msg, dict):
                    continue

                if "id" in msg and "method" in msg:
                    asyncio.create_task(self._handle_server_request(msg))
                    continue

                if "id" in msg and "method" not in msg:
                    fut = self._pending.pop(msg["id"], None)
                    if fut is not None and not fut.done():
                        if "error" in msg and msg["error"] is not None:
                            err_obj = msg["error"]
                            err_msg = (
                                err_obj.get("message")
                                if isinstance(err_obj, dict)
                                else str(err_obj)
                            ) or "Unknown ACP RPC error"
                            fut.set_exception(_AcpRpcError(str(err_msg)))
                        else:
                            fut.set_result(msg.get("result"))
                    continue

                if msg.get("method") == "session/update":
                    params = msg.get("params")
                    if isinstance(params, dict):
                        sid = str(params.get("sessionId") or "")
                        q = self._session_queues.get(sid)
                        if q is not None:
                            q.put_nowait(params)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            close_reason = f"agy acp reader error: {exc}"
        finally:
            stderr_tail = self.stderr_summary()
            full_reason = f"{close_reason} ({stderr_tail})" if stderr_tail else close_reason
            for fut in list(self._pending.values()):
                if not fut.done():
                    fut.set_exception(RuntimeError(full_reason))
            self._pending.clear()
            for q in list(self._session_queues.values()):
                q.put_nowait({"_eof": True, "error": full_reason})

    async def request(
        self,
        method: str,
        params: Optional[dict[str, Any]] = None,
        *,
        timeout: float = _ACP_SESSION_TIMEOUT_S,
    ) -> Any:
        loop = asyncio.get_running_loop()
        self._next_id += 1
        rid = self._next_id
        fut: asyncio.Future[Any] = loop.create_future()
        self._pending[rid] = fut
        try:
            await self._write_message(
                {
                    "jsonrpc": "2.0",
                    "id": rid,
                    "method": method,
                    "params": params if params is not None else {},
                }
            )
            return await asyncio.wait_for(fut, timeout=timeout)
        finally:
            self._pending.pop(rid, None)

    async def notify(self, method: str, params: Optional[dict[str, Any]] = None) -> None:
        await self._write_message(
            {
                "jsonrpc": "2.0",
                "method": method,
                "params": params if params is not None else {},
            }
        )

    def register_turn_queue(self, session_id: str) -> asyncio.Queue[dict[str, Any]]:
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._session_queues[session_id] = q
        return q

    def unregister_turn_queue(self, session_id: str) -> None:
        self._session_queues.pop(session_id, None)

    async def close(self) -> None:
        self._closed = True
        for fut in list(self._pending.values()):
            if not fut.done():
                fut.set_exception(RuntimeError("agy acp client closed"))
        self._pending.clear()

        proc = self._proc
        self._proc = None
        if proc is not None:
            if proc.stdin is not None and not proc.stdin.is_closing():
                with contextlib.suppress(Exception):
                    proc.stdin.close()
            if proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=2.5)
                except asyncio.TimeoutError:
                    with contextlib.suppress(ProcessLookupError):
                        proc.kill()
                    with contextlib.suppress(Exception):
                        await proc.wait()

        for task in (self._reader_task, self._stderr_task):
            if task is not None and not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
        self._reader_task = None
        self._stderr_task = None

        if self._workdir is not None:
            shutil.rmtree(self._workdir, ignore_errors=True)
            self._workdir = None


@dataclass
class _AgyAcpSession:
    session_id: str
    context_hash: str
    model_id: str = ""
    reasoning: str = ""
    prefix_hashes: list[str] = field(default_factory=list)
    prefix_skeletons: list[str] = field(default_factory=list)
    last_used: float = field(default_factory=time.monotonic)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    dirty: bool = False


def _session_prefix_matches(
    sess: _AgyAcpSession,
    msg_hashes: list[str],
    msg_skeletons: list[str],
) -> bool:
    plen = len(sess.prefix_hashes)
    if not (0 < plen < len(msg_hashes)):
        return False
    if msg_hashes[:plen] == sess.prefix_hashes:
        return True
    if (
        sess.prefix_skeletons
        and len(sess.prefix_skeletons) == plen
        and msg_hashes[0] == sess.prefix_hashes[0]
        and msg_skeletons[:plen] == sess.prefix_skeletons
    ):
        return True
    return False


class _AgyAcpManager:
    """Manages one persistent `_AgyAcpClient` and pooled ACP conversation sessions."""

    def __init__(self) -> None:
        self._client: Optional[_AgyAcpClient] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._connect_lock: Optional[asyncio.Lock] = None
        self._sessions: dict[str, _AgyAcpSession] = {}

    async def _reset_for_new_loop_if_needed(self) -> None:
        loop = asyncio.get_running_loop()
        if self._loop is not loop:
            old_client = self._client
            self._client = None
            self._sessions.clear()
            self._loop = loop
            self._connect_lock = asyncio.Lock()
            if old_client is not None:
                with contextlib.suppress(Exception):
                    await old_client.close()

    async def _ensure_client(self, exe: str) -> _AgyAcpClient:
        await self._reset_for_new_loop_if_needed()
        assert self._connect_lock is not None
        async with self._connect_lock:
            if self._client is not None and self._client.is_alive and self._client.exe == exe:
                return self._client
            if self._client is not None:
                with contextlib.suppress(Exception):
                    await self._client.close()
                self._client = None
                self._sessions.clear()
            client = _AgyAcpClient(exe)
            await client.start()
            self._client = client
            return client

    async def _evict_stale_sessions(self, client: _AgyAcpClient) -> None:
        now = time.monotonic()
        for sid, sess in list(self._sessions.items()):
            if sess.lock.locked():
                continue
            if sess.dirty or (now - sess.last_used) > _ACP_IDLE_TTL_S:
                self._sessions.pop(sid, None)
                with contextlib.suppress(Exception):
                    await client.request("session/close", {"sessionId": sid}, timeout=3.0)

        while len(self._sessions) >= _ACP_MAX_SESSIONS:
            unlocked = [s for s in self._sessions.values() if not s.lock.locked()]
            if not unlocked:
                break
            oldest = min(unlocked, key=lambda s: s.last_used)
            self._sessions.pop(oldest.session_id, None)
            with contextlib.suppress(Exception):
                await client.request("session/close", {"sessionId": oldest.session_id}, timeout=3.0)

    def _find_matching_session(
        self,
        context_hash: str,
        msg_hashes: list[str],
        msg_skeletons: list[str],
    ) -> Optional[_AgyAcpSession]:
        best: Optional[_AgyAcpSession] = None
        best_len = 0
        for sess in self._sessions.values():
            if sess.dirty or sess.context_hash != context_hash:
                continue
            plen = len(sess.prefix_hashes)
            if _session_prefix_matches(sess, msg_hashes, msg_skeletons):
                if plen > best_len:
                    best = sess
                    best_len = plen
        return best

    async def _create_session(
        self,
        client: _AgyAcpClient,
        context_hash: str,
    ) -> _AgyAcpSession:
        await self._evict_stale_sessions(client)
        cwd = str(client._workdir or Path(tempfile.gettempdir()))
        res = await client.request(
            "session/new",
            {"cwd": cwd, "mcpServers": []},
            timeout=_ACP_SESSION_TIMEOUT_S,
        )
        sid = str((res or {}).get("sessionId") or "")
        if not sid:
            raise _AcpStartupError("agy acp session/new returned empty sessionId")
        models_block = (res or {}).get("models")
        if isinstance(models_block, dict) and isinstance(models_block.get("availableModels"), list):
            parsed_models = [
                {
                    "id": str(m.get("modelId") or ""),
                    "label": str(m.get("name") or m.get("modelId") or ""),
                }
                for m in models_block["availableModels"]
                if isinstance(m, dict) and m.get("modelId")
            ]
            if parsed_models:
                _update_models_cache(parsed_models)

        sess = _AgyAcpSession(session_id=sid, context_hash=context_hash)
        self._sessions[sid] = sess
        return sess

    async def _apply_model_and_effort(
        self,
        client: _AgyAcpClient,
        sess: _AgyAcpSession,
        model_id: str,
        reasoning: str,
    ) -> None:
        if model_id and sess.model_id != model_id:
            try:
                await client.request(
                    "session/set_model",
                    {"sessionId": sess.session_id, "modelId": model_id},
                    timeout=_ACP_SESSION_TIMEOUT_S,
                )
            except _AcpRpcError:
                await client.request(
                    "session/set_config_option",
                    {"sessionId": sess.session_id, "configId": "model", "value": model_id},
                    timeout=_ACP_SESSION_TIMEOUT_S,
                )
            sess.model_id = model_id

        want_thought = ""
        if reasoning in _ACP_THOUGHT_VALUES and not any(model_id.endswith(s) for s in _TIER_SUFFIXES):
            want_thought = reasoning
        if want_thought and sess.reasoning != want_thought:
            with contextlib.suppress(Exception):
                await client.request(
                    "session/set_config_option",
                    {"sessionId": sess.session_id, "configId": "thought_level", "value": want_thought},
                    timeout=5.0,
                )
                sess.reasoning = want_thought

    def _build_acp_prompt_blocks(
        self,
        body: dict[str, Any],
        *,
        matched_prefix_len: int,
    ) -> list[dict[str, str]]:
        messages = body.get("messages") or []
        if matched_prefix_len > 0:
            start_idx = matched_prefix_len
            if (
                start_idx < len(messages)
                and isinstance(messages[start_idx], dict)
                and messages[start_idx].get("role") == "assistant"
            ):
                start_idx += 1
            text = build_cli_delta_prompt(body, start_idx, max_chars=_ACP_MAX_PROMPT_CHARS)
            for _ in range(2):
                utf8_len = len(text.encode("utf-8"))
                if utf8_len <= _ACP_MAX_PROMPT_UTF8_BYTES:
                    break
                shrunk_chars = max(8_000, int(len(text) * (_ACP_MAX_PROMPT_UTF8_BYTES - 4_000) / utf8_len))
                text = build_cli_delta_prompt(body, start_idx, max_chars=shrunk_chars)
            images = extract_acp_image_blocks(body, start_index=start_idx)
        else:
            text = build_cli_prompt(body, can_read_staged_files=False, max_chars=_ACP_MAX_PROMPT_CHARS)
            for _ in range(2):
                utf8_len = len(text.encode("utf-8"))
                if utf8_len <= _ACP_MAX_PROMPT_UTF8_BYTES:
                    break
                shrunk_chars = max(8_000, int(len(text) * (_ACP_MAX_PROMPT_UTF8_BYTES - 4_000) / utf8_len))
                text = build_cli_prompt(body, can_read_staged_files=False, max_chars=shrunk_chars)
            images = extract_acp_image_blocks(body, start_index=0)
        blocks: list[dict[str, str]] = [{"type": "text", "text": text}]
        blocks.extend(images)
        return blocks

    async def stream_turn(
        self,
        body: dict[str, Any],
        *,
        exe: str,
        model: str,
        reasoning: str = "",
    ) -> AsyncIterator[str]:
        client = await self._ensure_client(exe)
        avail_ids = [m["id"] for m in list_agy_models(exe)]
        selected_model = _apply_reasoning_variant(model or DEFAULT_AGY_MODELS[0]["id"], reasoning, avail_ids)
        context_hash, msg_hashes, msg_skeletons = _fingerprint_turn(body)

        candidate = self._find_matching_session(context_hash, msg_hashes, msg_skeletons)
        if candidate is not None:
            await candidate.lock.acquire()
            still_valid = (
                not candidate.dirty
                and client.is_alive
                and candidate.context_hash == context_hash
                and _session_prefix_matches(candidate, msg_hashes, msg_skeletons)
            )
            if not still_valid:
                candidate.lock.release()
                candidate = None

        if candidate is None:
            sess = await self._create_session(client, context_hash)
            await sess.lock.acquire()
            matched_prefix_len = 0
        else:
            sess = candidate
            matched_prefix_len = len(sess.prefix_hashes)

        emitter = AnthropicStreamEmitter(model=selected_model)
        splitter = StreamingToolCallSplitter()
        emitted_any = False

        def _emit_block(block: dict[str, Any]) -> list[str]:
            if block["type"] == "tool_use":
                return emitter.emit_tool_use_complete(block["name"], block["input"], tool_id=block["id"])
            return emitter.emit_text_delta(block["text"])

        prompt_task: Optional[asyncio.Task[Any]] = None
        queue: Optional[asyncio.Queue[dict[str, Any]]] = None
        try:
            await self._apply_model_and_effort(client, sess, selected_model, reasoning)
            prompt_blocks = self._build_acp_prompt_blocks(body, matched_prefix_len=matched_prefix_len)
            queue = client.register_turn_queue(sess.session_id)
            prompt_task = asyncio.create_task(
                client.request(
                    "session/prompt",
                    {"sessionId": sess.session_id, "prompt": prompt_blocks},
                    timeout=_ACP_TURN_TIMEOUT_S,
                )
            )

            while not prompt_task.done():
                wait_get = asyncio.create_task(queue.get())
                done, _ = await asyncio.wait(
                    {prompt_task, wait_get},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if wait_get in done:
                    item = wait_get.result()
                    if item.get("_eof"):
                        raise RuntimeError(str(item.get("error") or "agy acp connection closed"))
                    upd = item.get("update")
                    if isinstance(upd, dict) and upd.get("sessionUpdate") == "agent_message_chunk":
                        content = upd.get("content")
                        if isinstance(content, dict) and content.get("type") == "text":
                            chunk_txt = str(content.get("text") or "")
                            for blk in splitter.feed(chunk_txt):
                                for ev in _emit_block(blk):
                                    emitted_any = True
                                    yield ev
                                if emitter.loop_broken:
                                    break
                            if emitter.loop_broken:
                                break
                else:
                    wait_get.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await wait_get

            if not emitter.loop_broken:
                # Propagate prompt error if failed
                await prompt_task

                # Drain any trailing buffered updates arrived before prompt response
                while not queue.empty() and not emitter.loop_broken:
                    item = queue.get_nowait()
                    if item.get("_eof"):
                        continue
                    upd = item.get("update")
                    if isinstance(upd, dict) and upd.get("sessionUpdate") == "agent_message_chunk":
                        content = upd.get("content")
                        if isinstance(content, dict) and content.get("type") == "text":
                            chunk_txt = str(content.get("text") or "")
                            for blk in splitter.feed(chunk_txt):
                                for ev in _emit_block(blk):
                                    emitted_any = True
                                    yield ev
                                if emitter.loop_broken:
                                    break

                if not emitter.loop_broken:
                    for blk in splitter.flush():
                        for ev in _emit_block(blk):
                            emitted_any = True
                            yield ev
                        if emitter.loop_broken:
                            break

            if emitter.loop_broken:
                logger.warning("Aborting agy ACP turn due to tool-call loop: %s", emitter.loop_break_reason)
                sess.dirty = True
                self._sessions.pop(sess.session_id, None)
                with contextlib.suppress(Exception):
                    await client.notify("session/cancel", {"sessionId": sess.session_id})
                if prompt_task is not None and not prompt_task.done():
                    prompt_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError, asyncio.TimeoutError, Exception):
                        await asyncio.wait_for(prompt_task, timeout=2.0)
                for ev in emitter.finish():
                    emitted_any = True
                    yield ev
            else:
                for ev in emitter.finish():
                    emitted_any = True
                    yield ev

                sess.prefix_hashes = list(msg_hashes)
                sess.prefix_skeletons = list(msg_skeletons)
                sess.last_used = time.monotonic()
        except (asyncio.CancelledError, GeneratorExit):
            sess.dirty = True
            self._sessions.pop(sess.session_id, None)
            with contextlib.suppress(Exception):
                await client.notify("session/cancel", {"sessionId": sess.session_id})
            if prompt_task is not None and not prompt_task.done():
                prompt_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, asyncio.TimeoutError, Exception):
                    await asyncio.wait_for(prompt_task, timeout=2.0)
            raise
        except Exception:
            sess.dirty = True
            self._sessions.pop(sess.session_id, None)
            if prompt_task is not None and not prompt_task.done():
                prompt_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await prompt_task
            if emitted_any:
                raise
            raise
        finally:
            if prompt_task is not None and prompt_task.done() and not prompt_task.cancelled():
                with contextlib.suppress(Exception):
                    prompt_task.exception()
            client.unregister_turn_queue(sess.session_id)
            if sess.lock.locked():
                sess.lock.release()

    async def shutdown(self) -> None:
        client = self._client
        self._client = None
        self._sessions.clear()
        if client is not None:
            with contextlib.suppress(Exception):
                await client.close()


_acp_manager = _AgyAcpManager()


async def shutdown_agy_acp() -> None:
    """Close the persistent `agy acp` process and clear cached ACP sessions."""
    await _acp_manager.shutdown()


async def _run_agy_once(
    args: list[str],
    cwd: Path,
    env: dict[str, str],
) -> tuple[int, str, str]:
    """Execute agy once and return (returncode, stdout_text, stderr_text)."""
    proc = await asyncio.create_subprocess_exec(
        *args,
        cwd=str(cwd),
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout_bytes, stderr_bytes = await proc.communicate()
    except asyncio.CancelledError:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        await proc.wait()
        raise
    out_text = stdout_bytes.decode("utf-8", errors="replace").strip()
    err_text = stderr_bytes.decode("utf-8", errors="replace").strip()
    return int(proc.returncode or 0), out_text, err_text


async def _stream_agy_print_turn(
    body: dict[str, Any],
    *,
    exe: str,
    model: str,
    reasoning: str = "",
) -> AsyncIterator[str]:
    avail_ids = [m["id"] for m in list_agy_models(exe)]
    selected_model = _apply_reasoning_variant(model or DEFAULT_AGY_MODELS[0]["id"], reasoning, avail_ids)
    emitter = AnthropicStreamEmitter(model=selected_model)
    for ev in emitter.start_message():
        yield ev

    prompt_budget = 110_000 if os.name == "nt" else _ACP_MAX_PROMPT_CHARS
    with tempfile.TemporaryDirectory(prefix="rp-agy-") as tmp:
        tmp_dir = Path(tmp)
        staged = stage_turn_images(body, tmp_dir)
        prompt = build_cli_prompt(
            body,
            staged_images=staged,
            can_read_staged_files=True,
            max_chars=prompt_budget,
        )
        args = [
            exe,
            "-p",
            prompt,
            "--disable-slash-commands",
            "--dangerously-skip-permissions",
            "--model",
            selected_model,
        ]
        if _should_pass_effort_flag(selected_model, reasoning, avail_ids):
            args.extend(["--effort", reasoning])

        env = build_clean_subprocess_env()
        rc, out_text, err_text = await _run_agy_once(args, tmp_dir, env)

        if rc != 0 and not out_text and "--effort" in args and "--effort is not supported" in err_text.lower():
            args = _strip_effort_flag(args)
            rc, out_text, err_text = await _run_agy_once(args, tmp_dir, env)

        if rc != 0 and not out_text and "empty conversation id" in err_text.lower():
            await asyncio.sleep(0.8)
            rc, out_text, err_text = await _run_agy_once(args, tmp_dir, env)

    if rc != 0 and not out_text:
        raise RuntimeError(f"agy exited with {rc}: {err_text[:300]}")

    for block in parse_cli_tool_calls(out_text):
        if block["type"] == "tool_use":
            for ev in emitter.emit_tool_use_complete(block["name"], block["input"], tool_id=block["id"]):
                yield ev
        else:
            for ev in emitter.emit_text_delta(block["text"]):
                yield ev
        if emitter.loop_broken:
            logger.warning("Stopping agy oneshot turn due to tool-call loop: %s", emitter.loop_break_reason)
            break

    for ev in emitter.finish():
        yield ev


async def stream_agy_turn(
    body: dict[str, Any],
    *,
    model: str,
    reasoning: str = "",
) -> AsyncIterator[str]:
    exe = resolve_agy_bin()
    if not exe:
        raise RuntimeError("`agy` CLI not found.")

    disable_acp = str(os.environ.get("COMFY_AGY_DISABLE_ACP") or "").strip().lower() in ("1", "true", "yes")
    if not disable_acp:
        emitted = False
        try:
            async with contextlib.aclosing(
                _acp_manager.stream_turn(body, exe=exe, model=model, reasoning=reasoning)
            ) as acp_stream:
                async for chunk in acp_stream:
                    emitted = True
                    yield chunk
            return
        except (asyncio.CancelledError, GeneratorExit):
            raise
        except Exception as exc:
            if emitted or _is_non_fallback_llm_error(str(exc)):
                raise
            logger.warning("agy acp turn failed before output; falling back to `agy -p`: %s", exc)

    async for chunk in _stream_agy_print_turn(body, exe=exe, model=model, reasoning=reasoning):
        yield chunk
