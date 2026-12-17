"""Antigravity (`agy`) CLI subscription backend."""

from __future__ import annotations

import asyncio
import contextlib
import shutil
import subprocess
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

DEFAULT_AGY_MODELS: list[dict[str, str]] = [
    {"id": "gemini-4-neon-medium", "label": "Gemini 4 Neon (Medium)"},
    {"id": "gemini-4-neon-high", "label": "Gemini 4 Neon (High)"},
    {"id": "claude-opus-5-5-high", "label": "Claude Opus 5.5 (High)"},
]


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


def list_agy_models(agy_bin: Optional[str] = None) -> list[dict[str, str]]:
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
                return models
    except Exception:
        pass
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
    tiers = ("-low", "-medium", "-high", "-xhigh")
    base = model_id
    for suffix in tiers:
        if base.endswith(suffix):
            base = base[: -len(suffix)]
            break
    candidate = f"{base}-{reasoning}"
    if candidate in available_ids:
        return candidate
    return model_id


async def stream_agy_turn(
    body: dict[str, Any],
    *,
    model: str,
    reasoning: str = "",
) -> AsyncIterator[str]:
    exe = resolve_agy_bin()
    if not exe:
        raise RuntimeError("`agy` CLI not found.")
    avail_ids = [m["id"] for m in list_agy_models(exe)]
    selected_model = _apply_reasoning_variant(model or DEFAULT_AGY_MODELS[0]["id"], reasoning, avail_ids)
    emitter = AnthropicStreamEmitter(model=selected_model)
    for ev in emitter.start_message():
        yield ev

    with tempfile.TemporaryDirectory(prefix="rp-agy-") as tmp:
        tmp_dir = Path(tmp)
        staged = stage_turn_images(body, tmp_dir)
        prompt = build_cli_prompt(
            body,
            staged_images=staged,
            can_read_staged_files=True,
            max_chars=110_000,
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
        if reasoning in ("low", "medium", "high", "xhigh"):
            args.extend(["--effort", reasoning])
        proc = await asyncio.create_subprocess_exec(
            *args,
            cwd=str(tmp_dir),
            env=build_clean_subprocess_env(),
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
    if proc.returncode != 0 and not out_text:
        raise RuntimeError(f"agy exited with {proc.returncode}: {err_text[:300]}")

    for block in parse_cli_tool_calls(out_text):
        if block["type"] == "tool_use":
            for ev in emitter.emit_tool_use_complete(block["name"], block["input"], tool_id=block["id"]):
                yield ev
        else:
            for ev in emitter.emit_text_delta(block["text"]):
                yield ev

    for ev in emitter.finish():
        yield ev
