"""Claude Code (`claude`) CLI subscription backend (zero API credits; ANTHROPIC_API_KEY scrubbed)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import shutil
import tempfile
from pathlib import Path
from typing import Any, AsyncIterator, Optional

from .anthropic_sse import (
    AnthropicStreamEmitter,
    build_clean_subprocess_env,
    build_cli_prompt,
    parse_cli_tool_calls,
    stage_turn_images,
)

DEFAULT_CLAUDE_MODELS: list[dict[str, str]] = [
    {"id": "sonnet", "label": "Claude Sonnet (Subscription)"},
    {"id": "opus", "label": "Claude Opus (Subscription)"},
    {"id": "haiku", "label": "Claude Haiku (Subscription)"},
]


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


def probe_claude_readiness() -> dict[str, Any]:
    exe = resolve_claude_bin()
    return {
        "id": "claude",
        "label": "Claude Code (Sub)",
        "ready": exe is not None,
        "reason": "Ready (Claude OAuth)" if exe else "`claude` CLI not found",
        "models": list(DEFAULT_CLAUDE_MODELS),
    }


def _claude_effort_value(reasoning: str) -> str:
    """Map universal reasoning effort to Claude CLI --effort values."""
    val = (reasoning or "").strip().lower()
    if val in ("low", "medium", "high"):
        return val
    if val == "xhigh":
        return "max"
    return ""


async def _run_claude_once(
    args: list[str],
    cwd: Path,
    env: dict[str, str],
) -> tuple[int, list[str], str]:
    """Run Claude CLI once and return (returncode, text_chunks, stderr_text)."""
    proc = await asyncio.create_subprocess_exec(
        *args,
        cwd=str(cwd),
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    text_chunks: list[str] = []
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
                for blk in ev["message"].get("content") or []:
                    if isinstance(blk, dict) and blk.get("type") == "text":
                        text_chunks.append(str(blk.get("text") or ""))
            elif etype == "result" and isinstance(ev.get("result"), str) and not text_chunks:
                text_chunks.append(ev["result"])
        stderr_bytes = await proc.stderr.read() if proc.stderr else b""
        await proc.wait()
    except asyncio.CancelledError:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        await proc.wait()
        raise
    return int(proc.returncode or 0), text_chunks, stderr_bytes.decode("utf-8", errors="replace").strip()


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
    for ev in emitter.start_message():
        yield ev

    with tempfile.TemporaryDirectory(prefix="rp-claude-") as tmp:
        tmp_dir = Path(tmp)
        staged = stage_turn_images(body, tmp_dir)
        prompt = build_cli_prompt(
            body,
            staged_images=staged,
            can_read_staged_files=False,
            max_chars=120_000,
        )
        base_args = [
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
        effort_val = _claude_effort_value(reasoning)
        args = [*base_args, "--effort", effort_val] if effort_val else list(base_args)
        cli_env = build_clean_subprocess_env()
        rc, text_chunks, err_text = await _run_claude_once(args, tmp_dir, cli_env)
        low_err = err_text.lower()
        if (
            effort_val
            and rc != 0
            and not text_chunks
            and ("effort" in low_err or "unknown option" in low_err or "unrecognized" in low_err)
        ):
            rc, text_chunks, err_text = await _run_claude_once(base_args, tmp_dir, cli_env)

    full_text = "".join(text_chunks).strip()
    if rc != 0 and not full_text:
        raise RuntimeError(f"claude exited with {rc}: {err_text[:300]}")

    for block in parse_cli_tool_calls(full_text):
        if block["type"] == "tool_use":
            for ev in emitter.emit_tool_use_complete(block["name"], block["input"], tool_id=block["id"]):
                yield ev
        else:
            for ev in emitter.emit_text_delta(block["text"]):
                yield ev

    for ev in emitter.finish():
        yield ev
