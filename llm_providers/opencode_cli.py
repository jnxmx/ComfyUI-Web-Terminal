"""OpenCode (`opencode`) CLI & direct OpenAI-compatible HTTP backend."""

from __future__ import annotations

import asyncio
import contextlib
import copy
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any, AsyncIterator, Optional

import aiohttp

from .anthropic_sse import (
    AnthropicStreamEmitter,
    build_clean_subprocess_env,
    build_cli_prompt,
    parse_cli_tool_calls,
    stage_turn_images,
)
from .local_openai import (
    _anthropic_to_chat_completions,
    is_reasoning_param_error,
    translate_openai_sse_lines,
)

logger = logging.getLogger("ComfyUI-Web-Terminal.opencode_cli")

_FILE_REF_RE = re.compile(r"^\{file:(.+)\}$")
_ENV_REF_RE = re.compile(r"^\{env:([A-Za-z_][A-Za-z0-9_]*)\}$")
_INCOMPATIBLE_PKG_TOKENS = ("anthropic", "google", "gemini", "bedrock", "vertex")


def resolve_opencode_bin() -> Optional[str]:
    clean_path = build_clean_subprocess_env().get("PATH")
    found = shutil.which("opencode", path=clean_path)
    if found:
        return found
    for name in ("opencode", "opencode.exe", "opencode.cmd"):
        candidate = Path.home() / ".opencode" / "bin" / name
        if candidate.is_file():
            return str(candidate)
    return None


def _strip_jsonc(raw: str) -> str:
    """Strip // and /* */ comments and trailing commas outside JSON string literals."""
    out: list[str] = []
    i = 0
    n = len(raw)
    in_str = False
    while i < n:
        ch = raw[i]
        if in_str:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(raw[i + 1])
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
        if ch == "/" and i + 1 < n:
            nxt = raw[i + 1]
            if nxt == "/":
                i += 2
                while i < n and raw[i] not in ("\n", "\r"):
                    i += 1
                continue
            if nxt == "*":
                i += 2
                while i + 1 < n and not (raw[i] == "*" and raw[i + 1] == "/"):
                    i += 1
                i += 2 if i + 1 < n else 1
                continue
        out.append(ch)
        i += 1

    no_comments = "".join(out)
    # Remove trailing commas before } or ] outside strings
    cleaned: list[str] = []
    in_str = False
    m = len(no_comments)
    i = 0
    while i < m:
        ch = no_comments[i]
        if in_str:
            cleaned.append(ch)
            if ch == "\\" and i + 1 < m:
                cleaned.append(no_comments[i + 1])
                i += 2
                continue
            if ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            cleaned.append(ch)
            i += 1
            continue
        if ch == ",":
            j = i + 1
            while j < m and no_comments[j] in " \t\r\n":
                j += 1
            if j < m and no_comments[j] in ("}", "]"):
                i += 1
                continue
        cleaned.append(ch)
        i += 1
    return "".join(cleaned)


def _find_opencode_config_paths() -> list[Path]:
    paths: list[Path] = []
    explicit = os.environ.get("OPENCODE_CONFIG", "").strip()
    if explicit:
        paths.append(Path(explicit).expanduser())
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base_cfg = Path(xdg).expanduser() if xdg else (Path.home() / ".config")
    oc_dir = base_cfg / "opencode"
    for name in ("opencode.json", "opencode.jsonc", "config.json"):
        paths.append(oc_dir / name)
    return paths


def _load_opencode_config() -> tuple[dict[str, Any], Optional[Path]]:
    for cfg_path in _find_opencode_config_paths():
        try:
            if not cfg_path.is_file():
                continue
            raw = cfg_path.read_text(encoding="utf-8", errors="replace")
            parsed = json.loads(_strip_jsonc(raw))
            if isinstance(parsed, dict):
                return parsed, cfg_path.parent
        except Exception:
            continue
    return {}, None


def _resolve_opencode_value(val: Any, config_dir: Optional[Path]) -> str:
    if not isinstance(val, str):
        return ""
    s = val.strip()
    if not s:
        return ""
    env_m = _ENV_REF_RE.match(s)
    if env_m:
        return os.environ.get(env_m.group(1), "").strip()
    file_m = _FILE_REF_RE.match(s)
    if file_m:
        raw_path = file_m.group(1).strip()
        if not raw_path:
            return ""
        try:
            target = Path(raw_path).expanduser()
            if not target.is_absolute():
                base = config_dir or (Path.home() / ".config" / "opencode")
                target = base / target
            return target.read_text(encoding="utf-8", errors="replace").strip()
        except Exception:
            return ""
    return s


def _resolve_direct_openai_target(
    selected_model: str,
    *,
    config_override: Optional[tuple[dict[str, Any], Optional[Path]]] = None,
) -> Optional[dict[str, Any]]:
    if not selected_model or "/" not in selected_model:
        return None
    provider_id, model_sub_id = selected_model.split("/", 1)
    if not provider_id or not model_sub_id:
        return None

    cfg, cfg_dir = config_override if config_override is not None else _load_opencode_config()
    if not isinstance(cfg, dict):
        return None

    providers_map = cfg.get("providers")
    if not isinstance(providers_map, dict) or provider_id not in providers_map:
        providers_map = cfg.get("provider")
    if not isinstance(providers_map, dict):
        return None
    prov_cfg = providers_map.get(provider_id)
    if not isinstance(prov_cfg, dict):
        return None

    pkg = str(prov_cfg.get("package") or prov_cfg.get("npm") or "").lower()
    if any(tok in pkg for tok in _INCOMPATIBLE_PKG_TOKENS):
        return None
    if pkg and "openai-compatible" not in pkg and "openai" not in pkg:
        return None

    settings = prov_cfg.get("settings")
    if not isinstance(settings, dict):
        settings = prov_cfg.get("options")
    if not isinstance(settings, dict):
        settings = {}

    raw_base_url = settings.get("baseURL") or settings.get("base_url") or prov_cfg.get("baseURL") or ""
    base_url = _resolve_opencode_value(raw_base_url, cfg_dir)
    if not (base_url.startswith("http://") or base_url.startswith("https://")):
        return None

    models_map = prov_cfg.get("models")
    model_cfg = models_map.get(model_sub_id) if isinstance(models_map, dict) else None
    if isinstance(model_cfg, dict):
        if str(model_cfg.get("type") or "").lower() == "responses":
            return None
        upstream_model = str(model_cfg.get("modelID") or model_cfg.get("id") or model_sub_id)
    else:
        upstream_model = model_sub_id

    raw_api_key = settings.get("apiKey") or settings.get("api_key") or ""
    api_key = _resolve_opencode_value(raw_api_key, cfg_dir)

    resolved_headers: dict[str, str] = {}
    for hdr_src in (prov_cfg.get("headers"), settings.get("headers")):
        if isinstance(hdr_src, dict):
            for hk, hv in hdr_src.items():
                key_name = str(hk).strip()
                val_str = _resolve_opencode_value(hv, cfg_dir)
                if key_name and val_str:
                    resolved_headers[key_name] = val_str

    return {
        "base_url": base_url.rstrip("/"),
        "model": upstream_model,
        "api_key": api_key,
        "headers": resolved_headers,
    }


def _absolutize_file_refs(obj: Any, config_dir: Optional[Path]) -> Any:
    """Return a deep copy with relative {file:...} references resolved against config_dir."""
    if isinstance(obj, str):
        m = _FILE_REF_RE.match(obj.strip())
        if m:
            raw_path = m.group(1).strip()
            p = Path(raw_path).expanduser()
            if not p.is_absolute():
                base = config_dir or (Path.home() / ".config" / "opencode")
                p = (base / p).resolve()
            return f"{{file:{p}}}"
        return obj
    if isinstance(obj, dict):
        return {k: _absolutize_file_refs(v, config_dir) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_absolutize_file_refs(item, config_dir) for item in obj]
    return copy.deepcopy(obj)


def _build_isolated_opencode_config(cfg: dict[str, Any], cfg_dir: Optional[Path]) -> dict[str, Any]:
    """Build a minimal OpenCode config with MCP servers, plugins, and skills disabled.

    Uses `"effect": "ask"` so non-interactive `opencode run` auto-rejects all local
    tool calls without stripping built-in tool schemas (avoiding OpenCode Gateway's
    429 FreeUsageLimitError refusal on `opencode/*-free` models).
    """
    isolated: dict[str, Any] = {
        "lsp": False,
        "mcp": {"servers": {}},
        "plugins": [],
        "skills": [],
        # Use "ask" instead of "deny": non-interactive `opencode run` auto-rejects
        # all tool calls, while keeping tool schemas intact so OpenCode Gateway
        # does not reject `opencode/*-free` models with 429 FreeUsageLimitError.
        "permissions": [{"action": "*", "resource": "*", "effect": "ask"}],
    }
    for key in ("providers", "provider"):
        val = cfg.get(key)
        if isinstance(val, dict):
            isolated[key] = _absolutize_file_refs(val, cfg_dir)
    return isolated


async def _stream_direct_openai_turn(
    body: dict[str, Any],
    target: dict[str, Any],
    *,
    selected_model: str,
    reasoning: str = "",
) -> AsyncIterator[str]:
    payload = _anthropic_to_chat_completions(body, target["model"], reasoning=reasoning)
    req_headers: dict[str, str] = {"Accept": "text/event-stream"}
    for hk, hv in (target.get("headers") or {}).items():
        req_headers[hk] = hv
    api_key = str(target.get("api_key") or "").strip()
    if api_key and not any(k.lower() == "authorization" for k in req_headers):
        req_headers["Authorization"] = f"Bearer {api_key}"

    url = f"{target['base_url']}/chat/completions"
    timeout = aiohttp.ClientTimeout(total=None, connect=15, sock_read=300)
    req_payload = payload
    async with aiohttp.ClientSession(timeout=timeout) as session:
        for attempt in range(2):
            async with session.post(url, json=req_payload, headers=req_headers) as resp:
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
                    raise RuntimeError(f"OpenCode direct API error ({resp.status}): {err_txt[:300]}")

                async def _line_iter() -> AsyncIterator[bytes]:
                    buf = b""
                    async for chunk in resp.content.iter_any():
                        buf += chunk
                        while b"\n" in buf:
                            line, buf = buf.split(b"\n", 1)
                            yield line + b"\n"
                    if buf:
                        yield buf

                async for sse_chunk in translate_openai_sse_lines(_line_iter(), model=selected_model):
                    yield sse_chunk
                return


def _list_config_openai_models() -> list[dict[str, str]]:
    """Discover provider/model IDs configured directly as openai-compatible in opencode.json."""
    cfg, cfg_dir = _load_opencode_config()
    if not isinstance(cfg, dict):
        return []
    models: list[dict[str, str]] = []
    seen: set[str] = set()
    for section in ("providers", "provider"):
        pmap = cfg.get(section)
        if not isinstance(pmap, dict):
            continue
        for prov_id, prov_cfg in pmap.items():
            if not isinstance(prov_cfg, dict):
                continue
            raw_models = prov_cfg.get("models")
            if not isinstance(raw_models, dict):
                continue
            for model_key, model_cfg in raw_models.items():
                if isinstance(model_cfg, dict) and model_cfg.get("disabled"):
                    continue
                full_id = f"{prov_id}/{model_key}"
                if full_id in seen:
                    continue
                if _resolve_direct_openai_target(full_id, config_override=(cfg, cfg_dir)) is None:
                    continue
                seen.add(full_id)
                label = full_id
                if isinstance(model_cfg, dict) and model_cfg.get("name"):
                    label = f"{prov_id} · {model_cfg['name']}"
                models.append({"id": full_id, "label": str(label)})
    return models


def list_opencode_models(opencode_bin: Optional[str] = None) -> list[dict[str, str]]:
    exe = opencode_bin or resolve_opencode_bin()
    models: list[dict[str, str]] = []
    seen: set[str] = set()
    if exe:
        try:
            proc = subprocess.run(
                [exe, "models"],
                capture_output=True,
                text=True,
                timeout=10,
                env=build_clean_subprocess_env(),
            )
            if proc.returncode == 0 and proc.stdout:
                for line in proc.stdout.splitlines():
                    mid = line.strip()
                    if not mid or mid.startswith("#") or " " in mid or mid in seen:
                        continue
                    seen.add(mid)
                    models.append({"id": mid, "label": mid})
        except Exception:
            pass
    for item in _list_config_openai_models():
        if item["id"] not in seen:
            seen.add(item["id"])
            models.append(item)
    return models


def probe_opencode_readiness() -> dict[str, Any]:
    exe = resolve_opencode_bin()
    models = list_opencode_models(exe)
    ready = bool(models) and (exe is not None or bool(_list_config_openai_models()))
    if exe and models:
        reason = "Ready (opencode)"
    elif models:
        reason = "Ready (opencode.json direct)"
    elif not exe:
        reason = "`opencode` CLI not found"
    else:
        reason = "No models configured"
    return {
        "id": "opencode",
        "label": "OpenCode",
        "ready": ready,
        "reason": reason,
        "models": models,
    }


async def _run_opencode_cli_once(
    args: list[str],
    cwd: Path,
    env: dict[str, str],
) -> tuple[int, list[str], str]:
    """Run `opencode run` once and return (returncode, text_parts, stderr_text)."""
    proc = await asyncio.create_subprocess_exec(
        *args,
        cwd=str(cwd),
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    text_parts: list[str] = []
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
                text_parts.append(line)
                continue
            etype = ev.get("type")
            if etype == "text":
                part = ev.get("part")
                if isinstance(part, dict) and part.get("text"):
                    text_parts.append(str(part["text"]))
                elif isinstance(ev.get("text"), str):
                    text_parts.append(ev["text"])
            elif etype == "error":
                err_obj = ev.get("error") or {}
                raise RuntimeError(str(err_obj.get("message") or err_obj or "OpenCode error"))
        stderr_bytes = await proc.stderr.read() if proc.stderr else b""
        await proc.wait()
    except asyncio.CancelledError:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        await proc.wait()
        raise
    return int(proc.returncode or 0), text_parts, stderr_bytes.decode("utf-8", errors="replace").strip()


def _apply_reasoning_variant(model_id: str, reasoning: str, available_ids: list[str]) -> str:
    if not reasoning or not model_id:
        return model_id
    base = model_id
    for suffix in ("-low", "-medium", "-high", "-xhigh"):
        if base.endswith(suffix):
            base = base[: -len(suffix)]
            break
    candidate = f"{base}-{reasoning}"
    return candidate if candidate in available_ids else model_id


async def stream_opencode_turn(
    body: dict[str, Any],
    *,
    model: str,
    reasoning: str = "",
) -> AsyncIterator[str]:
    direct_target: Optional[dict[str, Any]] = None
    selected_model = model.strip() if isinstance(model, str) else ""

    if selected_model:
        cfg_pair = _load_opencode_config()
        if reasoning:
            base = selected_model
            for suffix in ("-low", "-medium", "-high", "-xhigh"):
                if base.endswith(suffix):
                    base = base[: -len(suffix)]
                    break
            variant_candidate = f"{base}-{reasoning}"
            if variant_candidate != selected_model:
                variant_target = _resolve_direct_openai_target(variant_candidate, config_override=cfg_pair)
                if variant_target is not None:
                    selected_model = variant_candidate
                    direct_target = variant_target
        if direct_target is None:
            direct_target = _resolve_direct_openai_target(selected_model, config_override=cfg_pair)

    if direct_target is None:
        exe = resolve_opencode_bin()
        models = list_opencode_models(exe)
        avail_ids = [m["id"] for m in models]
        selected_model = _apply_reasoning_variant(
            selected_model or (models[0]["id"] if models else ""),
            reasoning,
            avail_ids,
        )
        if selected_model:
            direct_target = _resolve_direct_openai_target(selected_model)
        if direct_target is None:
            if not exe:
                raise RuntimeError("`opencode` CLI not found.")
            if not selected_model:
                raise RuntimeError("No OpenCode model selected or available.")
    else:
        exe = None

    if direct_target is not None:
        async for sse_chunk in _stream_direct_openai_turn(
            body,
            direct_target,
            selected_model=selected_model,
            reasoning=reasoning,
        ):
            yield sse_chunk
        return

    assert exe is not None
    emitter = AnthropicStreamEmitter(model=selected_model)
    for ev in emitter.start_message():
        yield ev

    cfg, cfg_dir = _load_opencode_config()
    stable_workdir = Path(tempfile.gettempdir()) / "rp-opencode-workdir"
    stable_workdir.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="rp-opencode-") as tmp:
        tmp_dir = Path(tmp)
        xdg_root = tmp_dir / "xdg_config"
        oc_cfg_dir = xdg_root / "opencode"
        oc_cfg_dir.mkdir(parents=True, exist_ok=True)
        (oc_cfg_dir / "opencode.json").write_text(
            json.dumps(_build_isolated_opencode_config(cfg, cfg_dir), ensure_ascii=False),
            encoding="utf-8",
        )

        staged = stage_turn_images(body, tmp_dir)
        prompt = build_cli_prompt(
            body,
            staged_images=staged,
            can_read_staged_files=False,
            max_chars=120_000,
        )
        model_arg = selected_model
        used_variant = False
        if (
            reasoning in ("none", "low", "medium", "high", "xhigh")
            and "#" not in selected_model
            and not any(selected_model.endswith(s) for s in ("-low", "-medium", "-high", "-xhigh"))
        ):
            model_arg = f"{selected_model}#{reasoning}"
            used_variant = True

        def _build_args(m_arg: str) -> list[str]:
            cmd = [
                exe,
                "run",
                "--standalone",
                "--format",
                "json",
                "--archived",
                "-m",
                m_arg,
            ]
            for img_path in staged.values():
                cmd.extend(["-f", str(img_path)])
            cmd.append(prompt)
            return cmd

        cli_env = build_clean_subprocess_env()
        cli_env["XDG_CONFIG_HOME"] = str(xdg_root)

        rc, text_parts, err_text = await _run_opencode_cli_once(_build_args(model_arg), stable_workdir, cli_env)
        if used_variant and rc != 0 and not text_parts:
            rc, text_parts, err_text = await _run_opencode_cli_once(
                _build_args(selected_model), stable_workdir, cli_env
            )

    full_text = "".join(text_parts).strip()
    if rc != 0 and not full_text:
        raise RuntimeError(f"opencode exited with {rc}: {err_text[:300]}")

    for block in parse_cli_tool_calls(full_text):
        if block["type"] == "tool_use":
            for ev in emitter.emit_tool_use_complete(block["name"], block["input"], tool_id=block["id"]):
                yield ev
        else:
            for ev in emitter.emit_text_delta(block["text"]):
                yield ev
        if emitter.loop_broken:
            logger.warning("Stopping OpenCode CLI turn due to tool-call loop: %s", emitter.loop_break_reason)
            break

    for ev in emitter.finish():
        yield ev
