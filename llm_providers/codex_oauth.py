"""Codex / ChatGPT OAuth backend (~/.codex/auth.json -> chatgpt.com/backend-api/codex/responses)."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, AsyncIterator, Optional

import aiohttp

from .anthropic_sse import AnthropicStreamEmitter, extract_system_text
from .local_openai import is_reasoning_param_error

logger = logging.getLogger("ComfyUI-Web-Terminal.codex_oauth")

OPENAI_CODEX_CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
OPENAI_OAUTH_TOKEN_URL = "https://auth.openai.com/oauth/token"
CODEX_RESPONSES_URL = "https://chatgpt.com/backend-api/codex/responses"
TOKEN_REFRESH_SKEW_S = 120.0

DEFAULT_CODEX_MODELS: list[dict[str, str]] = [
    {"id": "gpt-5.6-luna", "label": "GPT-5.6 Luna"},
    {"id": "gpt-5.5", "label": "GPT-5.5"},
    {"id": "gpt-5.4", "label": "GPT-5.4"},
]


def _codex_home() -> Path:
    custom = os.environ.get("CODEX_HOME", "").strip()
    return Path(custom) if custom else Path.home() / ".codex"


def _auth_path() -> Path:
    return _codex_home() / "auth.json"


def _models_cache_path() -> Path:
    return _codex_home() / "models_cache.json"


def _decode_jwt_payload(token: str) -> Optional[dict[str, Any]]:
    parts = (token or "").split(".")
    if len(parts) < 2:
        return None
    try:
        padded = parts[1] + "=" * ((4 - len(parts[1]) % 4) % 4)
        return json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
    except Exception:
        return None


def _jwt_exp_s(token: str) -> Optional[float]:
    payload = _decode_jwt_payload(token)
    if not payload:
        return None
    exp = payload.get("exp")
    return float(exp) if isinstance(exp, (int, float)) else None


def _extract_account_id(auth_data: dict[str, Any]) -> Optional[str]:
    tokens = auth_data.get("tokens")
    if isinstance(tokens, dict):
        acct = tokens.get("account_id")
        if isinstance(acct, str) and acct.strip():
            return acct.strip()
        for key in ("id_token", "access_token"):
            tok = tokens.get(key)
            if isinstance(tok, str) and tok.strip():
                payload = _decode_jwt_payload(tok) or {}
                auth_claim = payload.get("https://api.openai.com/auth")
                if isinstance(auth_claim, dict):
                    cid = auth_claim.get("chatgpt_account_id")
                    if isinstance(cid, str) and cid.strip():
                        return cid.strip()
                cid = payload.get("chatgpt_account_id")
                if isinstance(cid, str) and cid.strip():
                    return cid.strip()
    return None


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".auth.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
            fh.write("\n")
        if os.name == "posix":
            os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def list_codex_models() -> list[dict[str, str]]:
    cache_path = _models_cache_path()
    if cache_path.is_file():
        try:
            raw = json.loads(cache_path.read_text(encoding="utf-8"))
            seen: set[str] = set()
            models: list[dict[str, str]] = []
            for item in [*(raw.get("models") or []), *(raw.get("data") or [])]:
                if not isinstance(item, dict):
                    continue
                mid = str(item.get("id") or item.get("slug") or item.get("name") or "").strip()
                if not mid or mid in seen:
                    continue
                vis = str(item.get("visibility") or "").lower()
                if vis == "hidden":
                    continue
                seen.add(mid)
                label = str(item.get("display_name") or mid).strip()
                models.append({"id": mid, "label": label})
            if models:
                return models
        except Exception:
            pass
    return list(DEFAULT_CODEX_MODELS)


def probe_codex_readiness() -> dict[str, Any]:
    ap = _auth_path()
    ready = False
    reason = "Sign in with `codex` (missing ~/.codex/auth.json)"
    if ap.is_file():
        try:
            parsed = json.loads(ap.read_text(encoding="utf-8"))
            tokens = parsed.get("tokens") if isinstance(parsed, dict) else None
            if isinstance(tokens, dict):
                access_tok = str(tokens.get("access_token") or "").strip()
                refresh_tok = str(tokens.get("refresh_token") or "").strip()
                if access_tok:
                    exp = _jwt_exp_s(access_tok)
                    now = time.time()
                    if exp is not None and exp <= now:
                        if refresh_tok and (now - exp) < 7 * 86400:
                            ready = True
                            reason = "Ready (ChatGPT OAuth)"
                        else:
                            reason = "ChatGPT OAuth session expired (sign in with `codex`)"
                    else:
                        ready = True
                        reason = "Ready (ChatGPT OAuth)"
                elif refresh_tok:
                    reason = "No active ChatGPT OAuth session"
                else:
                    reason = "Missing OAuth tokens in ~/.codex/auth.json"
            elif isinstance(parsed, dict) and parsed.get("OPENAI_API_KEY"):
                ready = True
                reason = "Ready (Codex key)"
            else:
                reason = "Missing OAuth tokens in ~/.codex/auth.json"
        except Exception:
            reason = "Unreadable ~/.codex/auth.json"
    return {
        "id": "codex",
        "label": "Codex / ChatGPT",
        "ready": ready,
        "reason": reason,
        "models": list_codex_models(),
    }


async def resolve_codex_credentials(session: aiohttp.ClientSession) -> tuple[str, Optional[str]]:
    ap = _auth_path()
    if not ap.is_file():
        raise RuntimeError("Codex OAuth file not found at ~/.codex/auth.json. Run `codex login` first.")
    raw = json.loads(ap.read_text(encoding="utf-8"))
    tokens = raw.get("tokens") if isinstance(raw, dict) else None
    if not isinstance(tokens, dict):
        raise RuntimeError("Missing OAuth tokens in ~/.codex/auth.json. Run `codex login`.")
    access_token = str(tokens.get("access_token") or "").strip()
    refresh_token = str(tokens.get("refresh_token") or "").strip()
    exp = _jwt_exp_s(access_token) if access_token else None

    if not access_token or (exp is not None and time.time() >= exp - TOKEN_REFRESH_SKEW_S):
        if not refresh_token:
            raise RuntimeError("Codex OAuth access token expired and no refresh_token is present.")
        async with session.post(
            OPENAI_OAUTH_TOKEN_URL,
            data={
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "client_id": OPENAI_CODEX_CLIENT_ID,
            },
            timeout=aiohttp.ClientTimeout(total=20),
        ) as resp:
            if resp.status >= 400:
                txt = await resp.text()
                raise RuntimeError(f"Codex OAuth refresh failed ({resp.status}): {txt[:200]}")
            refreshed = await resp.json()
        new_access = str(refreshed.get("access_token") or "").strip()
        if not new_access:
            raise RuntimeError("Codex OAuth refresh response missing access_token")
        tokens["access_token"] = new_access
        if refreshed.get("refresh_token"):
            tokens["refresh_token"] = refreshed["refresh_token"]
        if refreshed.get("id_token"):
            tokens["id_token"] = refreshed["id_token"]
        raw["tokens"] = tokens
        _atomic_write_json(ap, raw)
        access_token = new_access

    return access_token, _extract_account_id(raw)


def _anthropic_to_responses_payload(
    body: dict[str, Any],
    model: str,
    *,
    reasoning: str = "",
) -> dict[str, Any]:
    instructions = extract_system_text(body).strip() or "You are the ComfyUI assistant."
    input_items: list[dict[str, Any]] = []

    for msg in body.get("messages") or []:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "user")
        content = msg.get("content")
        if isinstance(content, str):
            item_type = "output_text" if role == "assistant" else "input_text"
            input_items.append({"type": "message", "role": role, "content": [{"type": item_type, "text": content}]})
            continue
        if not isinstance(content, list):
            continue

        msg_content: list[dict[str, Any]] = []

        def _flush_msg() -> None:
            if msg_content:
                input_items.append({"type": "message", "role": role, "content": list(msg_content)})
                msg_content.clear()

        for block in content:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "text":
                txt = str(block.get("text") or "")
                if txt:
                    item_type = "output_text" if role == "assistant" else "input_text"
                    msg_content.append({"type": item_type, "text": txt})
            elif btype == "image" and role == "user":
                src = block.get("source") or {}
                if src.get("type") == "base64" and src.get("data"):
                    media = src.get("media_type") or "image/png"
                    msg_content.append(
                        {"type": "input_image", "image_url": f"data:{media};base64,{src['data']}"}
                    )
            elif btype == "tool_use":
                _flush_msg()
                input_items.append(
                    {
                        "type": "function_call",
                        "call_id": str(block.get("id") or f"call_{uuid.uuid4().hex[:16]}"),
                        "name": str(block.get("name") or ""),
                        "arguments": json.dumps(block.get("input") or {}, ensure_ascii=False),
                    }
                )
            elif btype == "tool_result":
                _flush_msg()
                raw_out = block.get("content")
                tool_images: list[dict[str, Any]] = []
                if isinstance(raw_out, list):
                    text_parts: list[str] = []
                    for x in raw_out:
                        if isinstance(x, dict) and x.get("type") == "image":
                            src = x.get("source") or {}
                            if src.get("type") == "base64" and src.get("data"):
                                media = src.get("media_type") or "image/png"
                                tool_images.append(
                                    {
                                        "type": "input_image",
                                        "image_url": f"data:{media};base64,{src['data']}",
                                    }
                                )
                            else:
                                text_parts.append("[image result]")
                        elif isinstance(x, dict) and x.get("type") == "text":
                            text_parts.append(str(x.get("text") or ""))
                        elif isinstance(x, str):
                            text_parts.append(x)
                        else:
                            text_parts.append(json.dumps(x, ensure_ascii=False))
                    if tool_images:
                        text_parts.append("[Tool returned image(s); see attached input_image below]")
                    out_text = "\n".join(p for p in text_parts if p)
                elif isinstance(raw_out, str):
                    out_text = raw_out
                elif raw_out is None:
                    out_text = ""
                else:
                    out_text = json.dumps(raw_out, ensure_ascii=False)
                input_items.append(
                    {
                        "type": "function_call_output",
                        "call_id": str(block.get("tool_use_id") or ""),
                        "output": out_text,
                    }
                )
                if tool_images:
                    input_items.append(
                        {
                            "type": "message",
                            "role": "user",
                            "content": [
                                {"type": "input_text", "text": "Images returned by tool result:"},
                                *tool_images,
                            ],
                        }
                    )
        _flush_msg()

    tools: list[dict[str, Any]] = []
    for t in body.get("tools") or []:
        if not isinstance(t, dict) or not t.get("name"):
            continue
        tools.append(
            {
                "type": "function",
                "name": str(t["name"]),
                "description": str(t.get("description") or ""),
                "parameters": t.get("input_schema") or {"type": "object", "properties": {}},
                "strict": False,
            }
        )

    payload: dict[str, Any] = {
        "model": model,
        "instructions": instructions,
        "input": input_items,
        "stream": True,
        "store": False,
    }
    if reasoning in ("none", "low", "medium", "high", "xhigh"):
        payload["reasoning"] = {"effort": reasoning}
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"
        payload["parallel_tool_calls"] = True
    return payload


async def translate_codex_sse_lines(
    lines: AsyncIterator[bytes],
    *,
    model: str,
) -> AsyncIterator[str]:
    """Convert OpenAI Codex Responses SSE bytes stream into Anthropic SSE events."""
    emitter = AnthropicStreamEmitter(model=model)
    for ev in emitter.start_message():
        yield ev

    active_fn_item_id: Optional[str] = None
    active_fn_name: str = ""
    active_fn_args_parts: list[str] = []
    event_data_lines: list[str] = []

    def _process_event(data_str: str) -> list[str]:
        nonlocal active_fn_item_id, active_fn_name, active_fn_args_parts
        if not data_str or data_str == "[DONE]":
            return []
        try:
            ev = json.loads(data_str)
        except Exception:
            return []
        etype = ev.get("type")
        out: list[str] = []
        if etype == "response.output_text.delta":
            out.extend(emitter.emit_text_delta(str(ev.get("delta") or "")))
        elif etype == "response.output_item.added":
            item = ev.get("item") or {}
            if item.get("type") == "function_call":
                call_id = str(item.get("call_id") or item.get("id") or f"toolu_{uuid.uuid4().hex[:16]}")
                name = str(item.get("name") or "")
                tid, started_ev = emitter.start_tool_use(name, tool_id=call_id)
                if tid:
                    out.extend(started_ev)
                    active_fn_item_id = str(item.get("id") or call_id)
                    active_fn_name = name
                    active_fn_args_parts = []
                else:
                    active_fn_item_id = None
                    active_fn_name = ""
                    active_fn_args_parts = []
        elif etype == "response.function_call_arguments.delta":
            delta = str(ev.get("delta") or "")
            if delta and emitter.active_type == "tool_use":
                active_fn_args_parts.append(delta)
                out.extend(emitter.emit_tool_json_delta(delta))
        elif etype == "response.output_item.done":
            item = ev.get("item") or {}
            if item.get("type") == "function_call":
                if emitter.active_type == "tool_use" and emitter.next_index > 0:
                    out.extend(emitter.close_active_block())
                raw_args = (
                    item.get("arguments")
                    if isinstance(item.get("arguments"), str)
                    else "".join(active_fn_args_parts)
                )
                try:
                    parsed_args: Any = json.loads(raw_args) if raw_args else {}
                except Exception:
                    parsed_args = raw_args
                emitter.record_tool_signature(str(item.get("name") or active_fn_name), parsed_args)
                active_fn_item_id = None
                active_fn_name = ""
                active_fn_args_parts = []
            elif item.get("type") == "message" and emitter.active_type == "text":
                out.extend(emitter.close_active_block())
        elif etype == "response.failed":
            err = (ev.get("response") or {}).get("error") or {}
            msg = err.get("message") or "Codex response failed"
            raise RuntimeError(str(msg))
        return out

    async for raw_line in lines:
        line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
        if line == "":
            if event_data_lines:
                for chunk in _process_event("\n".join(event_data_lines)):
                    yield chunk
                event_data_lines.clear()
                if emitter.loop_broken:
                    logger.warning("Aborting Codex SSE stream due to tool-call loop: %s", emitter.loop_break_reason)
                    break
            continue
        if line.startswith("data:"):
            event_data_lines.append(line[5:].lstrip())

    if event_data_lines and not emitter.loop_broken:
        for chunk in _process_event("\n".join(event_data_lines)):
            yield chunk
        if emitter.loop_broken:
            logger.warning("Aborting Codex SSE stream due to tool-call loop: %s", emitter.loop_break_reason)

    for ev in emitter.finish():
        yield ev


async def stream_codex_turn(
    body: dict[str, Any],
    *,
    model: str,
    reasoning: str = "",
) -> AsyncIterator[str]:
    resolved_model = model or DEFAULT_CODEX_MODELS[0]["id"]
    payload = _anthropic_to_responses_payload(body, resolved_model, reasoning=reasoning)
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=None, connect=20, sock_read=120)) as session:
        token, account_id = await resolve_codex_credentials(session)
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
            "originator": "codex_cli_rs",
        }
        if account_id:
            headers["ChatGPT-Account-ID"] = account_id

        req_payload = payload
        for attempt in range(2):
            async with session.post(CODEX_RESPONSES_URL, headers=headers, json=req_payload) as resp:
                if resp.status >= 400:
                    err_txt = await resp.text()
                    if (
                        attempt == 0
                        and resp.status in (400, 422)
                        and "reasoning" in req_payload
                        and is_reasoning_param_error(err_txt)
                    ):
                        req_payload = {k: v for k, v in req_payload.items() if k != "reasoning"}
                        continue
                    raise RuntimeError(f"Codex API error ({resp.status}): {err_txt[:400]}")

                async def _line_iter() -> AsyncIterator[bytes]:
                    buf = b""
                    async for chunk in resp.content.iter_any():
                        buf += chunk
                        while b"\n" in buf:
                            line, buf = buf.split(b"\n", 1)
                            yield line + b"\n"
                    if buf:
                        yield buf

                async for sse_chunk in translate_codex_sse_lines(_line_iter(), model=resolved_model):
                    yield sse_chunk
                return
