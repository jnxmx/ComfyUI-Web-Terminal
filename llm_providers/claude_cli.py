"""Claude Code (`claude`) CLI subscription backend (zero API credits; ANTHROPIC_API_KEY scrubbed)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, AsyncIterator, Optional

from .anthropic_sse import (
    AnthropicStreamEmitter,
    build_clean_subprocess_env,
    build_cli_prompt,
    extract_acp_image_blocks,
    parse_cli_tool_calls,
)

logger = logging.getLogger("ComfyUI-Web-Terminal.claude_cli")

DEFAULT_CLAUDE_MODELS: list[dict[str, str]] = [
    {"id": "opus", "label": "Claude Opus (Latest)"},
    {"id": "opus[1m]", "label": "Claude Opus (1M Context)"},
    {"id": "sonnet", "label": "Claude Sonnet (Latest)"},
    {"id": "sonnet[1m]", "label": "Claude Sonnet (1M Context)"},
    {"id": "haiku", "label": "Claude Haiku (Latest)"},
    {"id": "opusplan", "label": "Claude Opus Plan"},
    {"id": "claude-opus-4-7", "label": "Claude Opus 4.7"},
    {"id": "claude-opus-4-6", "label": "Claude Opus 4.6"},
    {"id": "claude-sonnet-4-6", "label": "Claude Sonnet 4.6"},
    {"id": "claude-haiku-4-5", "label": "Claude Haiku 4.5"},
]

_MODELS_CACHE_TTL_S = 300.0
_MODELS_CACHE_LOCK = threading.Lock()
_MODELS_CACHE: Optional[list[dict[str, str]]] = None
_MODELS_CACHE_AT: float = 0.0

_AUTH_CACHE_TTL_S = 60.0
_AUTH_CACHE_LOCK = threading.Lock()
_AUTH_CACHE: Optional[tuple[bool, str]] = None
_AUTH_CACHE_AT: float = 0.0


def resolve_claude_bin() -> Optional[str]:
    clean_path = build_clean_subprocess_env().get("PATH")
    found = shutil.which("claude", path=clean_path)
    if found:
        return found
    candidates = [
        Path.home() / ".claude" / "local" / "claude",
        Path.home() / ".claude" / "local" / "claude.exe",
        Path.home() / ".local" / "bin" / "claude",
        Path.home() / ".local" / "bin" / "claude.exe",
        Path("/opt/homebrew/bin/claude"),
        Path("/usr/local/bin/claude"),
        Path.home() / ".npm-global" / "bin" / "claude",
    ]
    for path in candidates:
        if path.is_file():
            return str(path)
    return None


def _parse_claude_models_payload(raw_models: Any) -> list[dict[str, str]]:
    """Normalize Claude control_response initialize models[] entries into {id, label} dicts."""
    if not isinstance(raw_models, list):
        return []
    alias_displays = {"default", "sonnet", "opus", "haiku", "best", "fable"}
    seen: set[str] = set()
    parsed: list[dict[str, str]] = []
    for entry in raw_models:
        if not isinstance(entry, dict):
            continue
        val = str(entry.get("value") or entry.get("id") or entry.get("model") or "").strip()
        display = str(entry.get("displayName") or entry.get("display_name") or entry.get("label") or "").strip()
        resolved = str(entry.get("resolvedModel") or entry.get("resolved_model") or "").strip()

        if val.lower() == "default":
            if not resolved:
                continue
            model_id = resolved
        else:
            model_id = val or resolved

        if not model_id or model_id in seen:
            continue

        label = display or model_id
        if resolved and display.lower() in alias_displays and resolved.lower() not in display.lower():
            label = f"{display} ({resolved})"

        seen.add(model_id)
        parsed.append({"id": model_id, "label": label})
    return parsed


def list_claude_models(claude_bin: Optional[str] = None, *, force: bool = False) -> list[dict[str, str]]:
    """Query available Claude Code models via stream-json initialize control_request, with caching."""
    global _MODELS_CACHE, _MODELS_CACHE_AT
    if not force:
        with _MODELS_CACHE_LOCK:
            if _MODELS_CACHE is not None and (time.monotonic() - _MODELS_CACHE_AT) < _MODELS_CACHE_TTL_S:
                return list(_MODELS_CACHE)

    exe = claude_bin or resolve_claude_bin()
    if not exe:
        return list(DEFAULT_CLAUDE_MODELS)

    proc: Optional[subprocess.Popen[str]] = None
    discovered: list[dict[str, str]] = []
    try:
        proc = subprocess.Popen(
            [
                exe,
                "-p",
                "--input-format",
                "stream-json",
                "--output-format",
                "stream-json",
                "--verbose",
                "--tools",
                "",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=build_clean_subprocess_env(),
        )
        init_req = json.dumps(
            {
                "type": "control_request",
                "request_id": "rp_init",
                "request": {"subtype": "initialize"},
            }
        )
        assert proc.stdin is not None
        proc.stdin.write(init_req + "\n")
        proc.stdin.flush()

        result_holder: list[dict[str, str]] = []

        def _read_control_response() -> None:
            if proc is None or proc.stdout is None:
                return
            for raw_line in proc.stdout:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except Exception:
                    continue
                if ev.get("type") != "control_response":
                    continue
                resp = ev.get("response") or {}
                nested = resp.get("response") if isinstance(resp.get("response"), dict) else {}
                raw_models = nested.get("models") if "models" in nested else resp.get("models")
                parsed = _parse_claude_models_payload(raw_models)
                if parsed:
                    result_holder.extend(parsed)
                return

        reader = threading.Thread(target=_read_control_response, daemon=True)
        reader.start()
        reader.join(timeout=5.0)
        discovered = list(result_holder)
    except Exception:
        discovered = []
    finally:
        if proc is not None:
            with contextlib.suppress(Exception):
                if proc.stdin and not proc.stdin.closed:
                    proc.stdin.close()
            with contextlib.suppress(Exception):
                proc.terminate()
                try:
                    proc.wait(timeout=1.5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=1.0)
            for stream in (proc.stdout, proc.stderr):
                if stream is not None:
                    with contextlib.suppress(Exception):
                        stream.close()

    if discovered:
        with _MODELS_CACHE_LOCK:
            _MODELS_CACHE = list(discovered)
            _MODELS_CACHE_AT = time.monotonic()
        return discovered

    with _MODELS_CACHE_LOCK:
        if _MODELS_CACHE is not None:
            return list(_MODELS_CACHE)
    return list(DEFAULT_CLAUDE_MODELS)


def _probe_claude_auth(exe: str, *, force: bool = False) -> tuple[bool, str]:
    """Check Claude Code OAuth session via `claude auth status`, with caching and safe fallback."""
    global _AUTH_CACHE, _AUTH_CACHE_AT
    if not force:
        with _AUTH_CACHE_LOCK:
            if _AUTH_CACHE is not None and (time.monotonic() - _AUTH_CACHE_AT) < _AUTH_CACHE_TTL_S:
                return _AUTH_CACHE

    try:
        proc = subprocess.run(
            [exe, "auth", "status"],
            capture_output=True,
            text=True,
            timeout=4,
            env=build_clean_subprocess_env(),
        )
    except (subprocess.TimeoutExpired, OSError):
        return (True, "Ready (Claude OAuth)")

    if proc.returncode != 0:
        combined = f"{proc.stdout or ''}\n{proc.stderr or ''}".lower()
        if "unknown command" in combined or "unexpected argument" in combined:
            result = (True, "Ready (Claude OAuth)")
        else:
            result = (False, "Claude OAuth not signed in (run `claude auth login`)")
    else:
        result = (True, "Ready (Claude OAuth)")
        try:
            payload = json.loads(proc.stdout or "")
        except Exception:
            payload = None
        if isinstance(payload, dict):
            if payload.get("loggedIn") is False or str(payload.get("authMethod") or "").strip().lower() == "none":
                result = (False, "Claude OAuth not signed in (run `claude auth login`)")

    with _AUTH_CACHE_LOCK:
        _AUTH_CACHE = result
        _AUTH_CACHE_AT = time.monotonic()
    return result


def probe_claude_readiness(*, force: bool = False) -> dict[str, Any]:
    exe = resolve_claude_bin()
    if not exe:
        return {
            "id": "claude",
            "label": "Claude Code (Sub)",
            "ready": False,
            "reason": "`claude` CLI not found",
            "models": list(DEFAULT_CLAUDE_MODELS),
        }
    ready, reason = _probe_claude_auth(exe, force=force)
    models = list_claude_models(exe, force=force) if ready else list(DEFAULT_CLAUDE_MODELS)
    return {
        "id": "claude",
        "label": "Claude Code (Sub)",
        "ready": ready,
        "reason": reason,
        "models": models,
    }


def _claude_effort_value(reasoning: str) -> str:
    """Map universal reasoning effort to Claude CLI --effort values."""
    val = (reasoning or "").strip().lower()
    if val in ("low", "medium", "high"):
        return val
    if val == "xhigh":
        return "max"
    return ""


def _build_claude_stream_input(prompt: str, images: list[dict[str, str]]) -> bytes:
    """Build an NDJSON user message line with optional Anthropic base64 image blocks."""
    content: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
    for img in images:
        content.append(
            {
                "type": "image",
                "source": {
                    "type": "base64",
                    "media_type": img["mimeType"],
                    "data": img["data"],
                },
            }
        )
    payload = {
        "type": "user",
        "message": {
            "role": "user",
            "content": content,
        },
    }
    return (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")


async def _feed_stdin(proc: asyncio.subprocess.Process, payload: bytes) -> None:
    if proc.stdin is None:
        return
    try:
        proc.stdin.write(payload)
        await proc.stdin.drain()
    except (BrokenPipeError, ConnectionResetError, OSError):
        pass
    finally:
        with contextlib.suppress(BrokenPipeError, ConnectionResetError, OSError):
            proc.stdin.close()


async def _run_claude_once(
    args: list[str],
    cwd: Path,
    env: dict[str, str],
    stdin_payload: Optional[bytes] = None,
) -> tuple[int, list[str], str]:
    """Run Claude CLI once and return (returncode, text_chunks, error_text)."""
    proc = await asyncio.create_subprocess_exec(
        *args,
        cwd=str(cwd),
        env=env,
        stdin=asyncio.subprocess.PIPE if stdin_payload is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    feeder_task: Optional[asyncio.Task[None]] = None
    if stdin_payload is not None:
        feeder_task = asyncio.create_task(_feed_stdin(proc, stdin_payload))

    text_chunks: list[str] = []
    error_messages: list[str] = []
    result_is_error = False
    assert proc.stdout is not None
    try:
        while True:
            raw_line = await proc.stdout.readline()
            if not raw_line:
                break
            line = raw_line.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except Exception:
                continue
            etype = ev.get("type")
            if etype == "assistant" and isinstance(ev.get("message"), dict):
                blocks = ev["message"].get("content") or []
                if ev.get("error"):
                    err_parts = [
                        str(blk.get("text") or "").strip()
                        for blk in blocks
                        if isinstance(blk, dict) and blk.get("type") == "text"
                    ]
                    err_msg = " ".join(p for p in err_parts if p) or str(ev["error"]).strip()
                    if err_msg:
                        error_messages.append(err_msg)
                else:
                    for blk in blocks:
                        if isinstance(blk, dict) and blk.get("type") == "text":
                            text_chunks.append(str(blk.get("text") or ""))
            elif etype == "result":
                if ev.get("is_error"):
                    result_is_error = True
                    err_msg = str(ev.get("result") or ev.get("error") or "").strip()
                    if err_msg:
                        error_messages.append(err_msg)
                elif isinstance(ev.get("result"), str) and not text_chunks:
                    text_chunks.append(ev["result"])
        stderr_bytes = await proc.stderr.read() if proc.stderr else b""
        await proc.wait()
    except asyncio.CancelledError:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        await proc.wait()
        raise
    finally:
        if feeder_task is not None:
            if not feeder_task.done():
                feeder_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await feeder_task

    rc = int(proc.returncode or 0)
    stderr_text = stderr_bytes.decode("utf-8", errors="replace").strip()
    if result_is_error or (error_messages and not text_chunks):
        combined_parts = [*error_messages]
        if stderr_text and stderr_text not in combined_parts:
            combined_parts.append(stderr_text)
        return (rc or 1), [], " | ".join(p for p in combined_parts if p)
    return rc, text_chunks, stderr_text


async def stream_claude_turn(
    body: dict[str, Any],
    *,
    model: str,
    reasoning: str = "",
) -> AsyncIterator[str]:
    exe = resolve_claude_bin()
    if not exe:
        raise RuntimeError("`claude` CLI not found.")
    selected_model = model or DEFAULT_CLAUDE_MODELS[0]["id"]
    emitter = AnthropicStreamEmitter(model=selected_model)

    with tempfile.TemporaryDirectory(prefix="rp-claude-") as tmp:
        tmp_dir = Path(tmp)
        images = extract_acp_image_blocks(body, start_index=0, max_bytes=12 * 1024 * 1024)[-10:]
        prompt = build_cli_prompt(
            body,
            staged_images={},
            can_read_staged_files=False,
            max_chars=300_000,
        )
        if images:
            prompt += (
                "\n\n[Note: The referenced image(s) from the conversation and/or tool results are "
                "attached directly as image blocks in this message in chronological order. "
                "Inspect them visually to answer the user.]"
            )
        stdin_payload = _build_claude_stream_input(prompt, images)
        empty_mcp = tmp_dir / "empty_mcp.json"
        empty_mcp.write_text('{"mcpServers":{}}', encoding="utf-8")
        minimal_args = [
            exe,
            "-p",
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--verbose",
            "--tools",
            "",
            "--model",
            selected_model,
        ]
        isolation_args = [
            "--disable-slash-commands",
            "--strict-mcp-config",
            "--mcp-config",
            str(empty_mcp),
        ]
        base_args = [*minimal_args, *isolation_args]
        effort_val = _claude_effort_value(reasoning)
        args = [*base_args, "--effort", effort_val] if effort_val else list(base_args)
        cli_env = build_clean_subprocess_env()
        rc, text_chunks, err_text = await _run_claude_once(args, tmp_dir, cli_env, stdin_payload=stdin_payload)
        low_err = err_text.lower()
        if (
            effort_val
            and rc != 0
            and not text_chunks
            and ("effort" in low_err or "unknown option" in low_err or "unrecognized" in low_err)
        ):
            rc, text_chunks, err_text = await _run_claude_once(base_args, tmp_dir, cli_env, stdin_payload=stdin_payload)
            low_err = err_text.lower()
        if (
            rc != 0
            and not text_chunks
            and ("unknown option" in low_err or "unrecognized" in low_err)
        ):
            rc, text_chunks, err_text = await _run_claude_once(minimal_args, tmp_dir, cli_env, stdin_payload=stdin_payload)
            low_err = err_text.lower()
        if not images and rc != 0 and not text_chunks and "input-format" in low_err:
            legacy_args = [
                exe,
                "-p",
                prompt,
                "--output-format",
                "stream-json",
                "--verbose",
                "--tools",
                "",
                "--model",
                selected_model,
            ]
            rc, text_chunks, err_text = await _run_claude_once(legacy_args, tmp_dir, cli_env, stdin_payload=None)

    full_text = "".join(text_chunks).strip()
    if rc != 0 and not full_text:
        raise RuntimeError(f"claude exited with {rc}: {err_text[:300]}")

    for ev in emitter.start_message():
        yield ev

    for block in parse_cli_tool_calls(full_text):
        if block["type"] == "tool_use":
            for ev in emitter.emit_tool_use_complete(block["name"], block["input"], tool_id=block["id"]):
                yield ev
        else:
            for ev in emitter.emit_text_delta(block["text"]):
                yield ev
        if emitter.loop_broken:
            logger.warning("Stopping Claude CLI turn due to tool-call loop: %s", emitter.loop_break_reason)
            break

    for ev in emitter.finish():
        yield ev
