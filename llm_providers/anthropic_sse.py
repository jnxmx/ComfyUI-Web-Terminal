"""Anthropic Messages API SSE emitter, CLI tool-call envelope, and secret scrubbing helpers."""

from __future__ import annotations

import base64
import json
import os
import re
import uuid
from pathlib import Path
from typing import Any, Optional

_TOOL_CALL_OPEN = "<comfy_tool_call>"
_TOOL_CALL_CLOSE = "</comfy_tool_call>"
_TOOL_CALL_RE = re.compile(
    r"<comfy_tool_call>(.*?)</comfy_tool_call>",
    re.DOTALL,
)
_TOOL_CALL_FENCE_RE = re.compile(
    r"^\s*```(?:json)?\s*\n?(.*?)\n?\s*```\s*$",
    re.DOTALL | re.IGNORECASE,
)
_TOOL_CALL_TRAILING_NOISE = " \t\r\n}`],;"

_SCRUB_ENV_KEYS = frozenset(
    {
        "RUNPOD_API_KEY",
        "HF_TOKEN",
        "HUGGINGFACE_HUB_TOKEN",
        "HF_API_TOKEN",
        "CIVITAI_API_KEY",
        "RUNCOMFY_API_KEY",
        "COMFY_API_KEY",
        "COMFY_CLOUD_API_KEY",
        "COMFY_CLOUD_AUTH_TOKEN",
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "OPENAI_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "OPENROUTER_API_KEY",
        # Antigravity's local ag_proxy (exported to macOS launchd) can return 502 Bad Gateway for agy subprocesses.
        "AG_LS_PROXY",
    }
)


def build_clean_subprocess_env() -> dict[str, str]:
    """Return process env scrubbed of vendor API keys and tool secrets so CLIs use subscriptions only."""
    env = {k: v for k, v in os.environ.items() if k not in _SCRUB_ENV_KEYS}
    extra_bins = [
        str(Path.home() / ".local" / "bin"),
        str(Path.home() / ".opencode" / "bin"),
    ]
    if os.name == "nt":
        appdata = os.environ.get("APPDATA", "").strip()
        localappdata = os.environ.get("LOCALAPPDATA", "").strip()
        if appdata:
            extra_bins.append(str(Path(appdata) / "npm"))
        if localappdata:
            extra_bins.append(str(Path(localappdata) / "Microsoft" / "WinGet" / "Links"))
        extra_bins.extend(
            [
                str(Path.home() / "scoop" / "shims"),
                str(Path.home() / ".cargo" / "bin"),
            ]
        )
    else:
        extra_bins.extend(["/opt/homebrew/bin", "/usr/local/bin"])
    current_path = env.get("PATH", "")
    parts = [p for p in current_path.split(os.pathsep) if p]
    for b in reversed(extra_bins):
        if b not in parts and os.path.isdir(b):
            parts.insert(0, b)
    env["PATH"] = os.pathsep.join(parts)
    return env


def sse_event(event: str, data: dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


DEFAULT_MAX_DUPLICATE_TOOL_CALLS = 3
DEFAULT_MAX_TOOL_CALLS_PER_TURN = 64


def _canonical_tool_signature(name: str, tool_input: Any) -> str:
    try:
        canon = json.dumps(tool_input, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    except Exception:
        canon = repr(tool_input)
    return f"{name}\0{canon}"


class AnthropicStreamEmitter:
    """Stateful generator of valid Anthropic /v1/messages SSE frames."""

    def __init__(
        self,
        model: str = "desktop-agent",
        *,
        max_duplicate_tool_calls: int = DEFAULT_MAX_DUPLICATE_TOOL_CALLS,
        max_tool_calls_per_turn: int = DEFAULT_MAX_TOOL_CALLS_PER_TURN,
    ) -> None:
        self.model = model
        self.msg_id = f"msg_{uuid.uuid4().hex[:20]}"
        self.started = False
        self.next_index = 0
        self.active_index: Optional[int] = None
        self.active_type: Optional[str] = None
        self.used_tool = False
        self.max_duplicate_tool_calls = max(0, int(max_duplicate_tool_calls))
        self.max_tool_calls_per_turn = max(0, int(max_tool_calls_per_turn))
        self.tool_call_count = 0
        self._tool_call_sig_counts: dict[str, int] = {}
        self.loop_broken = False
        self.loop_break_reason: Optional[str] = None

    def record_tool_signature(self, name: str, tool_input: Any) -> bool:
        if self.loop_broken:
            return False
        if self.max_duplicate_tool_calls <= 0:
            return True
        sig = _canonical_tool_signature(name, tool_input)
        next_count = self._tool_call_sig_counts.get(sig, 0) + 1
        if next_count > self.max_duplicate_tool_calls:
            self.loop_broken = True
            self.loop_break_reason = f"repeated identical tool call '{name}' ({next_count}x in one response)"
            return False
        self._tool_call_sig_counts[sig] = next_count
        return True

    def start_message(self, input_tokens: int = 0) -> list[str]:
        if self.started:
            return []
        self.started = True
        return [
            sse_event(
                "message_start",
                {
                    "type": "message_start",
                    "message": {
                        "id": self.msg_id,
                        "type": "message",
                        "role": "assistant",
                        "model": self.model,
                        "content": [],
                        "stop_reason": None,
                        "stop_sequence": None,
                        "usage": {"input_tokens": input_tokens, "output_tokens": 0},
                    },
                },
            )
        ]

    def close_active_block(self) -> list[str]:
        if self.active_index is None:
            return []
        idx = self.active_index
        self.active_index = None
        self.active_type = None
        return [sse_event("content_block_stop", {"type": "content_block_stop", "index": idx})]

    def emit_text_delta(self, text: str) -> list[str]:
        if not text or self.loop_broken:
            return []
        out = self.start_message()
        if self.active_type != "text":
            out.extend(self.close_active_block())
            idx = self.next_index
            self.next_index += 1
            self.active_index = idx
            self.active_type = "text"
            out.append(
                sse_event(
                    "content_block_start",
                    {"type": "content_block_start", "index": idx, "content_block": {"type": "text", "text": ""}},
                )
            )
        out.append(
            sse_event(
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": self.active_index,
                    "delta": {"type": "text_delta", "text": text},
                },
            )
        )
        return out

    def start_tool_use(self, name: str, tool_id: Optional[str] = None) -> tuple[str, list[str]]:
        if self.loop_broken or (
            self.max_tool_calls_per_turn > 0 and self.tool_call_count >= self.max_tool_calls_per_turn
        ):
            if not self.loop_broken:
                self.loop_broken = True
                self.loop_break_reason = (
                    f"tool call ceiling exceeded ({self.max_tool_calls_per_turn} in one response)"
                )
            return "", []
        out = self.start_message()
        out.extend(self.close_active_block())
        tid = tool_id or f"toolu_{uuid.uuid4().hex[:20]}"
        idx = self.next_index
        self.next_index += 1
        self.tool_call_count += 1
        self.active_index = idx
        self.active_type = "tool_use"
        self.used_tool = True
        out.append(
            sse_event(
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": idx,
                    "content_block": {"type": "tool_use", "id": tid, "name": name, "input": {}},
                },
            )
        )
        return tid, out

    def emit_tool_json_delta(self, partial_json: str) -> list[str]:
        if self.active_type != "tool_use" or self.active_index is None or not partial_json:
            return []
        return [
            sse_event(
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": self.active_index,
                    "delta": {"type": "input_json_delta", "partial_json": partial_json},
                },
            )
        ]

    def emit_tool_use_complete(self, name: str, tool_input: dict[str, Any], tool_id: Optional[str] = None) -> list[str]:
        if not self.record_tool_signature(name, tool_input):
            return []
        tid, out = self.start_tool_use(name, tool_id=tool_id)
        if not tid:
            return []
        out.extend(self.emit_tool_json_delta(json.dumps(tool_input, ensure_ascii=False)))
        out.extend(self.close_active_block())
        return out

    def finish(self, stop_reason: Optional[str] = None, output_tokens: int = 0) -> list[str]:
        out = self.start_message()
        if self.next_index == 0:
            out.extend(self.emit_text_delta(""))
            if self.next_index == 0:
                idx = self.next_index
                self.next_index += 1
                self.active_index = idx
                self.active_type = "text"
                out.append(
                    sse_event(
                        "content_block_start",
                        {"type": "content_block_start", "index": idx, "content_block": {"type": "text", "text": ""}},
                    )
                )
        out.extend(self.close_active_block())
        resolved_stop = stop_reason or ("tool_use" if self.used_tool else "end_turn")
        out.append(
            sse_event(
                "message_delta",
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": resolved_stop, "stop_sequence": None},
                    "usage": {"output_tokens": output_tokens},
                },
            )
        )
        out.append(sse_event("message_stop", {"type": "message_stop"}))
        return out


def extract_system_text(body: dict[str, Any]) -> str:
    sys_val = body.get("system")
    if isinstance(sys_val, str):
        return sys_val
    if isinstance(sys_val, list):
        parts: list[str] = []
        for item in sys_val:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text") or ""))
        return "\n".join(p for p in parts if p)
    return ""


def _stringify_tool_result_content(
    content: Any,
    *,
    m_idx: int = -1,
    b_idx: int = -1,
    staged_images: Optional[dict[Any, Path]] = None,
    can_read_staged_files: bool = True,
) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        staged_map = staged_images or {}
        for sub_idx, item in enumerate(content):
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                if item.get("type") == "text":
                    parts.append(str(item.get("text") or ""))
                elif item.get("type") == "image":
                    spath = staged_map.get((m_idx, b_idx, sub_idx))
                    if spath is not None and can_read_staged_files:
                        parts.append(
                            f"[Tool Result Image file path (inspect with your file/image tool): {spath}]"
                        )
                    else:
                        parts.append("[image result]")
                else:
                    parts.append(json.dumps(item, ensure_ascii=False))
        return "\n".join(parts)
    if content is None:
        return ""
    return json.dumps(content, ensure_ascii=False)


def _write_base64_image(src: dict[str, Any], target_dir: Path, stem: str) -> Optional[Path]:
    if not isinstance(src, dict) or src.get("type") != "base64" or not src.get("data"):
        return None
    media = str(src.get("media_type") or "image/png").lower()
    ext = "jpg" if "jpeg" in media or "jpg" in media else ("webp" if "webp" in media else "png")
    out_path = target_dir / f"{stem}.{ext}"
    try:
        out_path.write_bytes(base64.b64decode(src["data"]))
        return out_path
    except Exception:
        return None


def stage_turn_images(body: dict[str, Any], target_dir: Path) -> dict[tuple[int, int, Optional[int]], Path]:
    """Write base64 image blocks from user messages and tool_result blocks to target_dir."""
    staged: dict[tuple[int, int, Optional[int]], Path] = {}
    messages = body.get("messages") or []
    user_counter = 0
    tool_counter = 0
    for m_idx, msg in enumerate(messages):
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for b_idx, block in enumerate(content):
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "image":
                user_counter += 1
                out_path = _write_base64_image(
                    block.get("source") or {},
                    target_dir,
                    f"attachment_{user_counter}",
                )
                if out_path is not None:
                    staged[(m_idx, b_idx, None)] = out_path
            elif btype == "tool_result" and isinstance(block.get("content"), list):
                for sub_idx, item in enumerate(block.get("content") or []):
                    if not isinstance(item, dict) or item.get("type") != "image":
                        continue
                    tool_counter += 1
                    out_path = _write_base64_image(
                        item.get("source") or {},
                        target_dir,
                        f"tool_image_{tool_counter}",
                    )
                    if out_path is not None:
                        staged[(m_idx, b_idx, sub_idx)] = out_path
    return staged


_SCHEMA_DROP_KEYS = frozenset({"description", "title", "examples", "$schema", "additionalProperties"})


def _compact_tool_schema(schema: Any) -> Any:
    """Recursively drop documentation-only metadata keys inside schema nodes, preserving property names."""
    if isinstance(schema, list):
        return [_compact_tool_schema(item) for item in schema]
    if not isinstance(schema, dict):
        return schema
    out: dict[str, Any] = {}
    for k, v in schema.items():
        if k in _SCHEMA_DROP_KEYS:
            continue
        if k == "properties" and isinstance(v, dict):
            out[k] = {
                prop_name: _compact_tool_schema(prop_schema)
                for prop_name, prop_schema in v.items()
            }
        else:
            out[k] = _compact_tool_schema(v)
    return out


def _trim_head_tail(text: str, budget: int, marker: str) -> str:
    """Trim text cleanly preserving head (70%) and tail (30%) around marker."""
    if budget <= 0:
        return ""
    if len(text) <= budget:
        return text
    if budget <= len(marker) + 32:
        return text[:budget]
    avail = budget - len(marker)
    head_len = int(avail * 0.7)
    tail_len = max(0, avail - head_len)
    if tail_len == 0:
        return text[:avail] + marker
    return text[:head_len] + marker + text[-tail_len:]


def _format_tools_block(
    tools: list[Any],
    *,
    compact_schema: bool = False,
    max_desc_chars: Optional[int] = None,
) -> str:
    if not tools:
        return ""
    tool_lines = [
        "[Available ComfyUI Tools]",
        "When you need to call one or more tools, emit ONLY valid JSON inside <comfy_tool_call>...</comfy_tool_call> tags:",
        '<comfy_tool_call>{"name": "TOOL_NAME", "input": {...}}</comfy_tool_call>',
        "You may emit multiple <comfy_tool_call>...</comfy_tool_call> blocks in one response to call tools in parallel. "
        "After emitting tool calls, stop and wait for their [Tool Result] messages before giving a final answer.",
        "",
    ]
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        tname = str(tool.get("name") or "").strip()
        if not tname:
            continue
        raw_schema = tool.get("input_schema") or {"type": "object", "properties": {}}
        if compact_schema:
            raw_schema = _compact_tool_schema(raw_schema)
        schema = json.dumps(raw_schema, ensure_ascii=False, separators=(",", ":") if compact_schema else None)
        if max_desc_chars == 0:
            tool_lines.append(f"- {tname}: {schema}")
            continue
        tdesc = str(tool.get("description") or "").strip()
        if max_desc_chars is not None and tdesc:
            tdesc = re.sub(r"\s+", " ", tdesc).strip()
            if len(tdesc) > max_desc_chars:
                tdesc = tdesc[: max(0, max_desc_chars - 3)].rstrip() + "..."
        tool_lines.append(f"- {tname}: {tdesc}\n  schema: {schema}")
    return "\n".join(tool_lines)


def _assemble_prompt_sections(
    sys_block: str,
    env_block: str,
    tools_block: str,
    transcript_blocks: list[str],
) -> str:
    sections = [s for s in (sys_block, env_block, tools_block) if s]
    sections.append("[Conversation Transcript]")
    sections.extend(transcript_blocks)
    return "\n\n".join(sections)


def _render_message_block(
    msg: dict[str, Any],
    *,
    m_idx: int,
    staged_images: dict[tuple[int, int, Optional[int]], Path],
    can_read_staged_files: bool,
) -> str:
    role = str(msg.get("role") or "user").capitalize()
    content = msg.get("content")
    if isinstance(content, str):
        return f"[{role}]\n{content}"
    if not isinstance(content, list):
        return ""
    msg_chunks: list[str] = []
    for b_idx, block in enumerate(content):
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text":
            txt = str(block.get("text") or "")
            if txt:
                msg_chunks.append(txt)
        elif btype == "image":
            spath = staged_images.get((m_idx, b_idx, None)) or staged_images.get((m_idx, b_idx))
            if spath is not None and can_read_staged_files:
                msg_chunks.append(f"[Attached Image file path (inspect with your file/image tool): {spath}]")
            else:
                msg_chunks.append("[Attached Image]")
        elif btype == "tool_use":
            call_obj = {"name": block.get("name"), "input": block.get("input") or {}}
            msg_chunks.append(
                f"[Tool Call id={block.get('id')}]\n<comfy_tool_call>{json.dumps(call_obj, ensure_ascii=False)}</comfy_tool_call>"
            )
        elif btype == "tool_result":
            res_txt = _stringify_tool_result_content(
                block.get("content"),
                m_idx=m_idx,
                b_idx=b_idx,
                staged_images=staged_images,
                can_read_staged_files=can_read_staged_files,
            )
            err_tag = " (is_error=true)" if block.get("is_error") else ""
            msg_chunks.append(f"[Tool Result for id={block.get('tool_use_id')}{err_tag}]\n{res_txt}")
    if not msg_chunks:
        return ""
    return f"[{role}]\n" + "\n".join(msg_chunks)


def _trim_transcript_to_budget(transcript_blocks: list[str], avail_chars: int) -> list[str]:
    """Fit transcript_blocks within avail_chars while preserving the initial user prompt and trimming oversized blocks."""
    if not transcript_blocks:
        return []
    sep_cost = 2 * len(transcript_blocks)
    avail = max(0, avail_chars - sep_cost)
    if sum(len(b) for b in transcript_blocks) <= avail:
        return transcript_blocks

    first = transcript_blocks[0]
    rest = list(transcript_blocks[1:])
    if not rest:
        return [_trim_head_tail(first, avail, "\n...[tool output trimmed]...\n")]

    first_cap = min(len(first), max(min(avail, 256), avail // 3), 8_000)
    if len(first) > first_cap:
        first = _trim_head_tail(first, first_cap, "\n...[prompt trimmed]...\n")

    rest_budget = max(0, avail - len(first))
    trimmed_rest = list(rest)
    fixed = [False] * len(trimmed_rest)
    while True:
        remaining = rest_budget - sum(len(b) for i, b in enumerate(trimmed_rest) if fixed[i])
        unfixed_idxs = [i for i, f in enumerate(fixed) if not f]
        if not unfixed_idxs:
            break
        fair_share = max(0, remaining // len(unfixed_idxs))
        newly_fixed = False
        for i in unfixed_idxs:
            if len(trimmed_rest[i]) <= fair_share:
                fixed[i] = True
                newly_fixed = True
        if not newly_fixed:
            for i in unfixed_idxs:
                trimmed_rest[i] = _trim_head_tail(
                    trimmed_rest[i],
                    fair_share,
                    "\n...[tool output trimmed]...\n",
                )
            break

    return [first] + trimmed_rest


def build_cli_prompt(
    body: dict[str, Any],
    *,
    staged_images: Optional[dict[Any, Path]] = None,
    can_read_staged_files: bool = True,
    max_chars: int = 0,
) -> str:
    """Render Anthropic messages + tools into a deterministic CLI prompt with <comfy_tool_call> protocol."""
    staged_images = staged_images or {}
    tools = body.get("tools") or []

    sys_text = extract_system_text(body)
    sys_block = f"[System Instructions]\n{sys_text}" if sys_text else ""

    env_block = (
        "[Environment Note]\n"
        "You are serving the ComfyUI agent running on the user's cloud pod. "
        "Do NOT inspect or modify files in the current working directory unless reading an explicitly attached image path below. "
        "When any [Attached Image file path ...] or [Tool Result Image file path ...] is listed, inspect those local image files with your file/image reading tool before answering."
    )

    tools_block = _format_tools_block(tools, compact_schema=False, max_desc_chars=None)

    transcript_blocks: list[str] = []
    for m_idx, msg in enumerate(body.get("messages") or []):
        if not isinstance(msg, dict):
            continue
        rendered = _render_message_block(
            msg,
            m_idx=m_idx,
            staged_images=staged_images,
            can_read_staged_files=can_read_staged_files,
        )
        if rendered:
            transcript_blocks.append(rendered)

    prompt = _assemble_prompt_sections(sys_block, env_block, tools_block, transcript_blocks)
    if max_chars <= 0 or len(prompt) <= max_chars:
        return prompt

    # Step 1: Compact tool schemas + cap descriptions to 180 chars
    tools_block = _format_tools_block(tools, compact_schema=True, max_desc_chars=180)
    prompt = _assemble_prompt_sections(sys_block, env_block, tools_block, transcript_blocks)
    if len(prompt) <= max_chars:
        return prompt

    min_sys_keep = (
        min(len(sys_block), 8_000)
        if max_chars >= 20_000
        else min(len(sys_block), max(0, max_chars // 4))
    )

    # Step 2: Trim [System Instructions] without dropping below min_sys_keep
    if sys_block:
        non_sys = _assemble_prompt_sections("", env_block, tools_block, transcript_blocks)
        target_sys = max(min_sys_keep, max_chars - len(non_sys) - 2)
        if len(sys_block) > target_sys:
            sys_block = _trim_head_tail(sys_block, target_sys, "\n...[system instructions trimmed]...\n")
            prompt = _assemble_prompt_sections(sys_block, env_block, tools_block, transcript_blocks)
            if len(prompt) <= max_chars:
                return prompt

    # Step 3: Compact/drop middle transcript turns while ALWAYS preserving transcript_blocks[0] and the last 2 messages
    if len(transcript_blocks) > 2:
        first_block = transcript_blocks[0]
        if len(first_block) > 8_000:
            first_block = _trim_head_tail(first_block, 8_000, "\n...[prompt trimmed]...\n")
        protected_tail = list(transcript_blocks[-2:])
        middle = [
            (blk[:1980] + "\n...[truncated]..." if len(blk) > 2_000 else blk)
            for blk in transcript_blocks[1:-2]
        ]
        transcript_blocks = [first_block] + middle + protected_tail
        prompt = _assemble_prompt_sections(sys_block, env_block, tools_block, transcript_blocks)
        if len(prompt) <= max_chars:
            return prompt

        omitted = False
        while middle and len(
            _assemble_prompt_sections(
                sys_block,
                env_block,
                tools_block,
                [first_block] + (["[... earlier turns omitted ...]"] if omitted else []) + middle + protected_tail,
            )
        ) > max_chars:
            middle.pop(0)
            omitted = True
        transcript_blocks = [first_block] + (["[... earlier turns omitted ...]"] if omitted else []) + middle + protected_tail
        prompt = _assemble_prompt_sections(sys_block, env_block, tools_block, transcript_blocks)
        if len(prompt) <= max_chars:
            return prompt

    # Step 4: Drop tool descriptions completely
    tools_block = _format_tools_block(tools, compact_schema=True, max_desc_chars=0)
    prompt = _assemble_prompt_sections(sys_block, env_block, tools_block, transcript_blocks)
    if len(prompt) <= max_chars:
        return prompt

    # Step 5: Trim sys_block down to min_sys_keep, then trim oversized transcript blocks (e.g. giant latest tool_result)
    if sys_block and len(sys_block) > min_sys_keep:
        sys_block = _trim_head_tail(sys_block, min_sys_keep, "\n...[system instructions trimmed]...\n")
        prompt = _assemble_prompt_sections(sys_block, env_block, tools_block, transcript_blocks)
        if len(prompt) <= max_chars:
            return prompt

    if transcript_blocks:
        fixed_len = len(_assemble_prompt_sections(sys_block, env_block, tools_block, []))
        avail_transcript = max(256, max_chars - fixed_len)
        transcript_blocks = _trim_transcript_to_budget(transcript_blocks, avail_transcript)
        prompt = _assemble_prompt_sections(sys_block, env_block, tools_block, transcript_blocks)
        if len(prompt) <= max_chars:
            return prompt

    # Final safety guard only for tiny synthetic max_chars
    if sys_block:
        non_sys = _assemble_prompt_sections("", env_block, tools_block, transcript_blocks)
        avail_sys = max(0, max_chars - len(non_sys) - 2)
        sys_block = _trim_head_tail(sys_block, avail_sys, "\n...[system instructions trimmed]...\n") if avail_sys > 0 else ""
        prompt = _assemble_prompt_sections(sys_block, env_block, tools_block, transcript_blocks)
    return prompt


_VALID_ACP_MIME_TYPES = frozenset({"image/png", "image/jpeg", "image/gif", "image/webp"})


def _normalize_acp_mime(raw_media: Any) -> str:
    media = str(raw_media or "image/png").split(";")[0].strip().lower()
    if media == "image/jpg":
        media = "image/jpeg"
    return media if media in _VALID_ACP_MIME_TYPES else "image/png"


def extract_acp_image_blocks(
    body: dict[str, Any],
    *,
    start_index: int = 0,
    max_bytes: int = 12 * 1024 * 1024,
) -> list[dict[str, str]]:
    """Collect inline base64 ACP image blocks from messages[start_index:]."""
    blocks: list[dict[str, str]] = []
    messages = body.get("messages") or []
    for m_idx in range(max(0, start_index), len(messages)):
        msg = messages[m_idx]
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for item in content:
            if not isinstance(item, dict):
                continue
            itype = item.get("type")
            sources: list[dict[str, Any]] = []
            if itype == "image":
                src = item.get("source")
                if isinstance(src, dict):
                    sources.append(src)
            elif itype == "tool_result" and isinstance(item.get("content"), list):
                for sub in item.get("content") or []:
                    if isinstance(sub, dict) and sub.get("type") == "image":
                        src = sub.get("source")
                        if isinstance(src, dict):
                            sources.append(src)
            for src in sources:
                if src.get("type") != "base64":
                    continue
                data = str(src.get("data") or "").strip()
                if not data or (len(data) * 3 // 4) > max_bytes:
                    continue
                blocks.append(
                    {
                        "type": "image",
                        "mimeType": _normalize_acp_mime(src.get("media_type")),
                        "data": data,
                    }
                )
    return blocks


def build_cli_delta_prompt(body: dict[str, Any], start_index: int, *, max_chars: int = 0) -> str:
    """Render only new messages[start_index:] for continuation inside an existing stateful session."""
    messages = body.get("messages") or []
    delta_blocks: list[str] = []
    empty_staged: dict[tuple[int, int, Optional[int]], Path] = {}
    for m_idx in range(max(0, start_index), len(messages)):
        msg = messages[m_idx]
        if not isinstance(msg, dict):
            continue
        rendered = _render_message_block(
            msg,
            m_idx=m_idx,
            staged_images=empty_staged,
            can_read_staged_files=False,
        )
        if rendered:
            delta_blocks.append(rendered)
    reminder = (
        "Continue the task. If you need to call a ComfyUI tool, emit valid JSON inside "
        '<comfy_tool_call>{"name": "...", "input": {...}}</comfy_tool_call> tags and stop to wait for the result.'
    )
    if not delta_blocks:
        return reminder
    joined = "\n\n".join(delta_blocks)
    if max_chars > 0:
        budget = max_chars - len(reminder) - 2
        if budget <= 0:
            return reminder[:max_chars]
        if len(joined) > budget:
            joined = _trim_head_tail(joined, budget, "\n...[tool output trimmed]...\n")
    return joined + "\n\n" + reminder


def _strip_trailing_json_commas(text: str) -> str:
    """Remove trailing commas before '}' or ']' outside JSON string literals."""
    out: list[str] = []
    in_str = False
    n = len(text)
    i = 0
    while i < n:
        ch = text[i]
        if in_str:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            out.append(ch)
            i += 1
            continue
        if ch == ",":
            j = i + 1
            while j < n and text[j] in " \t\r\n":
                j += 1
            if j < n and text[j] in ("}", "]"):
                i += 1
                continue
        out.append(ch)
        i += 1
    return "".join(out)


def _decode_tool_call_json(raw_json: str) -> Optional[dict[str, Any]]:
    """Decode a <comfy_tool_call> JSON object, tolerating fences, trailing commas, and extra closing delimiters."""
    text = raw_json.strip()
    fence_match = _TOOL_CALL_FENCE_RE.match(text)
    if fence_match:
        text = fence_match.group(1).strip()
    brace_idx = text.find("{")
    if brace_idx == -1:
        return None
    candidate = text[brace_idx:]

    def _is_valid_call(obj: Any) -> bool:
        return isinstance(obj, dict) and isinstance(obj.get("name"), str) and bool(obj["name"].strip())

    try:
        parsed = json.loads(candidate)
        return parsed if _is_valid_call(parsed) else None
    except Exception:
        pass

    decoder = json.JSONDecoder(strict=False)
    for variant in (candidate, _strip_trailing_json_commas(candidate)):
        try:
            parsed, end = decoder.raw_decode(variant)
        except Exception:
            continue
        if _is_valid_call(parsed) and variant[end:].strip(_TOOL_CALL_TRAILING_NOISE) == "":
            return parsed
    return None


def _parse_single_tool_call(raw_json: str, full_tag: str) -> dict[str, Any]:
    parsed = _decode_tool_call_json(raw_json)
    if parsed is not None:
        tool_input = parsed.get("input")
        if not isinstance(tool_input, dict):
            tool_input = {}
        return {
            "type": "tool_use",
            "id": f"toolu_{uuid.uuid4().hex[:20]}",
            "name": parsed["name"].strip(),
            "input": tool_input,
        }
    return {"type": "text", "text": full_tag}


class StreamingToolCallSplitter:
    """Incrementally split streamed text deltas into text and <comfy_tool_call> blocks."""

    def __init__(self) -> None:
        self._buf = ""
        self._in_tag = False

    def _trailing_open_prefix_len(self, text: str) -> int:
        max_check = min(len(text), len(_TOOL_CALL_OPEN) - 1)
        for length in range(max_check, 0, -1):
            if _TOOL_CALL_OPEN.startswith(text[-length:]):
                return length
        return 0

    def feed(self, chunk: str) -> list[dict[str, Any]]:
        if not chunk:
            return []
        self._buf += chunk
        blocks: list[dict[str, Any]] = []
        while self._buf:
            if not self._in_tag:
                open_idx = self._buf.find(_TOOL_CALL_OPEN)
                if open_idx != -1:
                    if open_idx > 0:
                        blocks.append({"type": "text", "text": self._buf[:open_idx]})
                    self._buf = self._buf[open_idx + len(_TOOL_CALL_OPEN) :]
                    self._in_tag = True
                    continue
                hold = self._trailing_open_prefix_len(self._buf)
                emit_len = len(self._buf) - hold
                if emit_len > 0:
                    blocks.append({"type": "text", "text": self._buf[:emit_len]})
                    self._buf = self._buf[emit_len:]
                break

            close_idx = self._buf.find(_TOOL_CALL_CLOSE)
            if close_idx == -1:
                break
            raw_inner = self._buf[:close_idx].strip()
            full_tag = f"{_TOOL_CALL_OPEN}{self._buf[:close_idx]}{_TOOL_CALL_CLOSE}"
            self._buf = self._buf[close_idx + len(_TOOL_CALL_CLOSE) :]
            self._in_tag = False
            blocks.append(_parse_single_tool_call(raw_inner, full_tag))
        return blocks

    def flush(self) -> list[dict[str, Any]]:
        if not self._buf:
            return []
        rem = self._buf
        was_in_tag = self._in_tag
        self._buf = ""
        self._in_tag = False
        if was_in_tag:
            return [_parse_single_tool_call(rem.strip(), f"{_TOOL_CALL_OPEN}{rem}")]
        return parse_cli_tool_calls(rem) if _TOOL_CALL_OPEN in rem else [{"type": "text", "text": rem}]


def parse_cli_tool_calls(text: str) -> list[dict[str, Any]]:
    """Split CLI model output into ordered Anthropic content blocks (text and tool_use)."""
    blocks: list[dict[str, Any]] = []
    pos = 0
    for match in _TOOL_CALL_RE.finditer(text):
        prefix = text[pos : match.start()].strip()
        if prefix:
            blocks.append({"type": "text", "text": prefix})
        blocks.append(_parse_single_tool_call(match.group(1).strip(), match.group(0)))
        pos = match.end()

    tail = text[pos:].strip()
    if tail:
        blocks.append({"type": "text", "text": tail})
    if not blocks:
        blocks.append({"type": "text", "text": text})
    return blocks


def is_title_generation_request(body: dict[str, Any]) -> bool:
    """Detect comfy-agent's background thread-title call so we don't spawn a heavy CLI turn for it."""
    if body.get("tools"):
        return False
    model = str(body.get("model") or "").lower()
    sys_text = extract_system_text(body).lower()
    max_tokens = int(body.get("max_tokens") or 0)
    if "title" in sys_text and max_tokens <= 256:
        return True
    if "haiku" in model and max_tokens <= 128:
        return True
    return False


def generate_fast_title(body: dict[str, Any]) -> str:
    """Derive a clean short thread title directly from the first user prompt."""
    for msg in body.get("messages") or []:
        if not isinstance(msg, dict) or msg.get("role") != "user":
            continue
        content = msg.get("content")
        raw = ""
        if isinstance(content, str):
            raw = content
        elif isinstance(content, list):
            raw = " ".join(
                str(b.get("text") or "")
                for b in content
                if isinstance(b, dict) and b.get("type") == "text"
            )
        raw = re.sub(r"\s+", " ", raw).strip()
        if raw:
            words = raw.split(" ")[:7]
            title = " ".join(words).strip(" .,:;!?\"'")
            if len(title) > 56:
                title = title[:53].rstrip() + "..."
            return title or "ComfyUI Chat"
    return "ComfyUI Chat"
