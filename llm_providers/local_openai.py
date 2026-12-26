"""Ollama & LM Studio local OpenAI-compatible backend."""

from __future__ import annotations

import json
import logging
import urllib.request
import uuid
from typing import Any, AsyncIterator, Optional

import aiohttp

from .anthropic_sse import AnthropicStreamEmitter, extract_system_text

logger = logging.getLogger("ComfyUI-Web-Terminal.local_openai")

OLLAMA_BASE = "http://127.0.0.1:11434"
LMSTUDIO_BASE = "http://127.0.0.1:1234"


def is_reasoning_param_error(err_text: str) -> bool:
    """Return True when an upstream error indicates a reasoning/effort parameter was rejected."""
    low = (err_text or "").lower()
    if "reasoning" not in low and "effort" not in low:
        return False
    return any(
        tok in low
        for tok in (
            "unsupported",
            "unknown",
            "unrecognized",
            "invalid",
            "not allowed",
            "not permitted",
            "extra_forbidden",
            "extra inputs",
            "does not support",
            "unexpected",
        )
    )


def _http_get_json_sync(url: str, timeout: float = 1.2) -> Optional[dict[str, Any]]:
    try:
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status == 200:
                return json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None
    return None


def probe_local_openai_readiness() -> dict[str, Any]:
    models: list[dict[str, str]] = []
    sources: list[str] = []

    ollama_data = _http_get_json_sync(f"{OLLAMA_BASE}/api/tags")
    if isinstance(ollama_data, dict):
        sources.append("Ollama")
        for m in ollama_data.get("models") or []:
            if isinstance(m, dict) and m.get("name"):
                name = str(m["name"])
                models.append({"id": f"ollama/{name}", "label": f"Ollama · {name}"})

    lms_data = _http_get_json_sync(f"{LMSTUDIO_BASE}/v1/models")
    if isinstance(lms_data, dict):
        sources.append("LM Studio")
        for m in lms_data.get("data") or []:
            if isinstance(m, dict) and m.get("id"):
                mid = str(m["id"])
                models.append({"id": f"lmstudio/{mid}", "label": f"LM Studio · {mid}"})

    ready = bool(models)
    if ready:
        reason = f"Ready ({', '.join(sources)})"
    elif sources:
        reason = f"{', '.join(sources)} running, no models loaded"
    else:
        reason = "Start Ollama (11434) or LM Studio (1234)"

    return {
        "id": "local_openai",
        "label": "Ollama / LM Studio",
        "ready": ready,
        "reason": reason,
        "models": models,
    }


def _anthropic_to_chat_completions(
    body: dict[str, Any],
    model_name: str,
    *,
    reasoning: str = "",
) -> dict[str, Any]:
    oai_messages: list[dict[str, Any]] = []
    sys_text = extract_system_text(body)
    if sys_text:
        oai_messages.append({"role": "system", "content": sys_text})

    for msg in body.get("messages") or []:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "user")
        content = msg.get("content")
        if isinstance(content, str):
            oai_messages.append({"role": role, "content": content})
            continue
        if not isinstance(content, list):
            continue

        if role == "assistant":
            text_parts: list[str] = []
            tool_calls: list[dict[str, Any]] = []
            for block in content:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "text":
                    text_parts.append(str(block.get("text") or ""))
                elif block.get("type") == "tool_use":
                    tool_calls.append(
                        {
                            "id": str(block.get("id") or f"call_{uuid.uuid4().hex[:16]}"),
                            "type": "function",
                            "function": {
                                "name": str(block.get("name") or ""),
                                "arguments": json.dumps(block.get("input") or {}, ensure_ascii=False),
                            },
                        }
                    )
            entry: dict[str, Any] = {"role": "assistant", "content": "\n".join(text_parts) or None}
            if tool_calls:
                entry["tool_calls"] = tool_calls
            oai_messages.append(entry)
        else:
            user_parts: list[dict[str, Any]] = []

            def _flush_user() -> None:
                if user_parts:
                    if len(user_parts) == 1 and user_parts[0]["type"] == "text":
                        oai_messages.append({"role": "user", "content": user_parts[0]["text"]})
                    else:
                        oai_messages.append({"role": "user", "content": list(user_parts)})
                    user_parts.clear()

            for block in content:
                if not isinstance(block, dict):
                    continue
                btype = block.get("type")
                if btype == "text":
                    txt = str(block.get("text") or "")
                    if txt:
                        user_parts.append({"type": "text", "text": txt})
                elif btype == "image":
                    src = block.get("source") or {}
                    if src.get("type") == "base64" and src.get("data"):
                        media = src.get("media_type") or "image/png"
                        user_parts.append(
                            {"type": "image_url", "image_url": {"url": f"data:{media};base64,{src['data']}"}}
                        )
                elif btype == "tool_result":
                    _flush_user()
                    raw_out = block.get("content")
                    tool_images: list[dict[str, Any]] = []
                    if isinstance(raw_out, list):
                        text_parts_tr: list[str] = []
                        for x in raw_out:
                            if isinstance(x, dict) and x.get("type") == "image":
                                src = x.get("source") or {}
                                if src.get("type") == "base64" and src.get("data"):
                                    media = src.get("media_type") or "image/png"
                                    tool_images.append(
                                        {
                                            "type": "image_url",
                                            "image_url": {"url": f"data:{media};base64,{src['data']}"},
                                        }
                                    )
                                else:
                                    text_parts_tr.append("[image result]")
                            elif isinstance(x, dict) and x.get("type") == "text":
                                text_parts_tr.append(str(x.get("text") or ""))
                            elif isinstance(x, str):
                                text_parts_tr.append(x)
                            else:
                                text_parts_tr.append(json.dumps(x, ensure_ascii=False))
                        if tool_images:
                            text_parts_tr.append("[Tool returned image(s); see attached image_url below]")
                        out_text = "\n".join(p for p in text_parts_tr if p)
                    elif isinstance(raw_out, str):
                        out_text = raw_out
                    elif raw_out is None:
                        out_text = ""
                    else:
                        out_text = json.dumps(raw_out, ensure_ascii=False)
                    oai_messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": str(block.get("tool_use_id") or ""),
                            "content": out_text,
                        }
                    )
                    if tool_images:
                        oai_messages.append(
                            {
                                "role": "user",
                                "content": [
                                    {"type": "text", "text": "Images returned by tool result:"},
                                    *tool_images,
                                ],
                            }
                        )
            _flush_user()

    tools: list[dict[str, Any]] = []
    for t in body.get("tools") or []:
        if not isinstance(t, dict) or not t.get("name"):
            continue
        tools.append(
            {
                "type": "function",
                "function": {
                    "name": str(t["name"]),
                    "description": str(t.get("description") or ""),
                    "parameters": t.get("input_schema") or {"type": "object", "properties": {}},
                },
            }
        )

    payload: dict[str, Any] = {
        "model": model_name,
        "messages": oai_messages,
        "stream": True,
    }
    if reasoning in ("none", "low", "medium", "high", "xhigh"):
        payload["reasoning_effort"] = reasoning
    if body.get("max_tokens"):
        payload["max_tokens"] = int(body["max_tokens"])
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"
    return payload


async def translate_openai_sse_lines(
    lines: AsyncIterator[bytes],
    *,
    model: str,
) -> AsyncIterator[str]:
    """Convert OpenAI /v1/chat/completions SSE stream into Anthropic SSE events."""
    emitter = AnthropicStreamEmitter(model=model)
    for ev in emitter.start_message():
        yield ev

    active_tool_slots: dict[int, tuple[str, str, list[str]]] = {}

    async for raw_line in lines:
        line = raw_line.decode("utf-8", errors="replace").strip()
        if not line or not line.startswith("data:"):
            continue
        data_str = line[5:].lstrip()
        if data_str == "[DONE]":
            break
        try:
            chunk = json.loads(data_str)
        except Exception:
            continue
        choices = chunk.get("choices") or []
        if not choices:
            continue
        delta = choices[0].get("delta") or {}
        text = delta.get("content")
        if text:
            for ev in emitter.emit_text_delta(str(text)):
                yield ev
        for tc in delta.get("tool_calls") or []:
            idx = int(tc.get("index", 0))
            fn = tc.get("function") or {}
            if idx not in active_tool_slots:
                tid = str(tc.get("id") or f"toolu_{uuid.uuid4().hex[:18]}")
                name = str(fn.get("name") or "")
                active_tool_slots[idx] = (tid, name, [])
            elif fn.get("name") and not active_tool_slots[idx][1]:
                tid, _, buf = active_tool_slots[idx]
                active_tool_slots[idx] = (tid, str(fn["name"]), buf)
            if fn.get("arguments"):
                active_tool_slots[idx][2].append(str(fn["arguments"]))
        if emitter.max_tool_calls_per_turn > 0 and len(active_tool_slots) > emitter.max_tool_calls_per_turn:
            logger.warning(
                "Aborting OpenAI-compatible SSE stream due to tool-call ceiling (%d)",
                emitter.max_tool_calls_per_turn,
            )
            break

    for idx in sorted(active_tool_slots):
        tid, name, args_parts = active_tool_slots[idx]
        raw_args = "".join(args_parts)
        try:
            parsed = json.loads(raw_args) if raw_args else {}
        except Exception:
            parsed = {}
        if not isinstance(parsed, dict):
            parsed = {}
        for ev in emitter.emit_tool_use_complete(name, parsed, tool_id=tid):
            yield ev
        if emitter.loop_broken:
            logger.warning("Stopping OpenAI-compatible turn due to tool-call loop: %s", emitter.loop_break_reason)
            break

    for ev in emitter.finish():
        yield ev


async def stream_local_openai_turn(
    body: dict[str, Any],
    *,
    model: str,
    reasoning: str = "",
) -> AsyncIterator[str]:
    if model.startswith("lmstudio/"):
        base_url = LMSTUDIO_BASE
        model_name = model[len("lmstudio/") :]
    elif model.startswith("ollama/"):
        base_url = OLLAMA_BASE
        model_name = model[len("ollama/") :]
    else:
        probe = probe_local_openai_readiness()
        first = (probe.get("models") or [{}])[0].get("id", "")
        if first.startswith("lmstudio/"):
            base_url = LMSTUDIO_BASE
            model_name = first[len("lmstudio/") :]
        elif first.startswith("ollama/"):
            base_url = OLLAMA_BASE
            model_name = first[len("ollama/") :]
        else:
            raise RuntimeError("No running Ollama or LM Studio models found.")

    payload = _anthropic_to_chat_completions(body, model_name, reasoning=reasoning)
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=None, connect=10, sock_read=180)) as session:
        url = f"{base_url}/v1/chat/completions"
        req_payload = payload
        for attempt in range(2):
            async with session.post(url, json=req_payload) as resp:
                if resp.status >= 400:
                    err_txt = await resp.text()
                    if (
                        attempt == 0
                        and resp.status in (400, 422)
                        and "reasoning_effort" in req_payload
                        and is_reasoning_param_error(err_txt)
                    ):
                        req_payload = {k: v for k, v in req_payload.items() if k != "reasoning_effort"}
                        continue
                    raise RuntimeError(f"Local model error ({resp.status}): {err_txt[:300]}")

                async def _line_iter() -> AsyncIterator[bytes]:
                    buf = b""
                    async for chunk in resp.content.iter_any():
                        buf += chunk
                        while b"\n" in buf:
                            line, buf = buf.split(b"\n", 1)
                            yield line + b"\n"
                    if buf:
                        yield buf

                async for sse_chunk in translate_openai_sse_lines(_line_iter(), model=model or model_name):
                    yield sse_chunk
                return
