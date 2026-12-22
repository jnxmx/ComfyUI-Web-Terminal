"""Desktop LLM Provider Router dispatching Anthropic /v1/messages turns to desktop backends."""

from __future__ import annotations

import asyncio
import threading
import time
from pathlib import Path
from typing import Any, AsyncIterator, Optional

from ..config import CONFIG_PATH, load_config, sanitize_agent_llm, save_config
from .agy_cli import probe_agy_readiness, stream_agy_turn
from .anthropic_sse import (
    AnthropicStreamEmitter,
    generate_fast_title,
    is_title_generation_request,
)
from .claude_cli import probe_claude_readiness, stream_claude_turn
from .codex_oauth import probe_codex_readiness, stream_codex_turn
from .local_openai import probe_local_openai_readiness, stream_local_openai_turn
from .opencode_cli import probe_opencode_readiness, stream_opencode_turn

PROVIDER_ORDER = ("comfy_cloud", "codex", "antigravity", "claude", "opencode", "local_openai")


class LLMRouter:
    """Discovers desktop LLM backends, persists selection, and streams Anthropic SSE turns."""

    PROVIDERS_CACHE_TTL_S = 30.0

    def __init__(self, config_path: Path = CONFIG_PATH) -> None:
        self.config_path = config_path
        self._cache_lock = threading.Lock()
        self._cached_providers: Optional[list[dict[str, Any]]] = None
        self._cached_at: float = 0.0

    def get_selection(self) -> dict[str, str]:
        cfg = load_config(self.config_path)
        return sanitize_agent_llm(cfg.get("agent_llm"))

    def set_selection(self, provider: str, model: str = "", reasoning: str = "") -> dict[str, str]:
        clean = sanitize_agent_llm({"provider": provider, "model": model, "reasoning": reasoning})
        saved = save_config({"agent_llm": clean}, self.config_path)
        return sanitize_agent_llm(saved.get("agent_llm"))

    def list_providers(self, *, force: bool = False) -> dict[str, Any]:
        now = time.monotonic()
        providers: Optional[list[dict[str, Any]]] = None
        if not force:
            with self._cache_lock:
                if (
                    self._cached_providers is not None
                    and (now - self._cached_at) < self.PROVIDERS_CACHE_TTL_S
                ):
                    providers = list(self._cached_providers)
        if providers is None:
            providers = [
                {
                    "id": "comfy_cloud",
                    "label": "Comfy Cloud (Native)",
                    "ready": True,
                    "available": True,
                    "models": [],
                    "detail": "Native ComfyUI Cloud",
                },
                probe_codex_readiness(),
                probe_agy_readiness(),
                probe_claude_readiness(force=force),
                probe_opencode_readiness(),
                probe_local_openai_readiness(),
            ]
            with self._cache_lock:
                self._cached_providers = list(providers)
                self._cached_at = time.monotonic()
        sel = self.get_selection()
        return {
            "ok": True,
            "selected": sel,
            "providers": providers,
        }

    async def list_providers_async(self, *, force: bool = False) -> dict[str, Any]:
        return await asyncio.to_thread(self.list_providers, force=force)

    async def stream_turn(self, body: dict[str, Any]) -> AsyncIterator[str]:
        if is_title_generation_request(body):
            title = generate_fast_title(body)
            emitter = AnthropicStreamEmitter(model=str(body.get("model") or "desktop-title"))
            for ev in emitter.emit_text_delta(title):
                yield ev
            for ev in emitter.finish(stop_reason="end_turn"):
                yield ev
            return

        sel = self.get_selection()
        provider = sel["provider"]
        model = sel["model"]
        reasoning = sel.get("reasoning", "")

        if provider == "codex":
            async for chunk in stream_codex_turn(body, model=model, reasoning=reasoning):
                yield chunk
        elif provider == "antigravity":
            async for chunk in stream_agy_turn(body, model=model, reasoning=reasoning):
                yield chunk
        elif provider == "claude":
            async for chunk in stream_claude_turn(body, model=model, reasoning=reasoning):
                yield chunk
        elif provider == "opencode":
            async for chunk in stream_opencode_turn(body, model=model, reasoning=reasoning):
                yield chunk
        elif provider == "local_openai":
            async for chunk in stream_local_openai_turn(body, model=model, reasoning=reasoning):
                yield chunk
        else:
            raise RuntimeError(f"Unsupported desktop LLM provider: {provider}")
