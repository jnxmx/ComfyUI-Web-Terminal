"""Persistent configuration storage for ComfyUI-Web-Terminal standalone agent mode."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any

PLUGIN_DIR = Path(__file__).resolve().parent
CONFIG_PATH = PLUGIN_DIR / "standalone_agent_config.json"

DEFAULT_AGENT_LLM: dict[str, str] = {
    "provider": "comfy_cloud",
    "model": "",
    "reasoning": "",
}
VALID_AGENT_PROVIDERS = ("comfy_cloud", "codex", "antigravity", "claude", "opencode", "local_openai")
VALID_AGENT_REASONING = ("", "none", "low", "medium", "high", "xhigh")


def sanitize_agent_llm(raw: Any) -> dict[str, str]:
    """Validate and normalize the selected standalone LLM provider, model & reasoning level."""
    cfg = dict(DEFAULT_AGENT_LLM)
    if not isinstance(raw, dict):
        return cfg
    provider = str(raw.get("provider") or "").strip().lower()
    if provider in VALID_AGENT_PROVIDERS:
        cfg["provider"] = provider
    model = raw.get("model")
    if isinstance(model, str):
        cfg["model"] = model.strip()[:120]
    reasoning = str(raw.get("reasoning") or "").strip().lower()
    if reasoning in VALID_AGENT_REASONING:
        cfg["reasoning"] = reasoning
    return cfg


def load_config(config_path: Path = CONFIG_PATH) -> dict[str, Any]:
    """Load standalone agent configuration from disk, returning defaults if missing or invalid."""
    data: dict[str, Any] = {
        "agent_llm": dict(DEFAULT_AGENT_LLM),
    }
    if not config_path.exists():
        return data
    try:
        raw = config_path.read_text(encoding="utf-8")
        parsed = json.loads(raw)
        if isinstance(parsed, dict) and "agent_llm" in parsed:
            data["agent_llm"] = sanitize_agent_llm(parsed.get("agent_llm"))
    except (OSError, ValueError):
        pass
    return data


def save_config(updates: dict[str, Any], config_path: Path = CONFIG_PATH) -> dict[str, Any]:
    """Atomically merge and persist standalone agent configuration with restrictive permissions."""
    current = load_config(config_path)
    if "agent_llm" in updates:
        current["agent_llm"] = sanitize_agent_llm(updates["agent_llm"])

    config_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".standalone_cfg.", dir=str(config_path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(current, fh, indent=2)
            fh.write("\n")
        if os.name == "posix":
            os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, config_path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return current
