"""Pluggable LLM adapter interface.

The project runs 100% deterministically without any API key when LLM_PROVIDER=none.
LLM outputs are strictly advisory and never bypass server-side guardrails or
confirmation-ID enforcement.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol

import httpx

from app.config import Settings, get_settings


@dataclass
class LLMReply:
    text: str
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    estimated_cost_usd: float = 0.0
    model: str = "deterministic"


class LLMAdapter(Protocol):
    """Protocol implemented by optional external LLM providers."""

    provider_name: str

    async def complete(
        self,
        *,
        system_prompt: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
    ) -> LLMReply: ...


class DisabledLLMAdapter:
    """Default adapter keeping Twiggy Genie fully functional without an API key."""

    provider_name = "deterministic"

    async def complete(
        self,
        *,
        system_prompt: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
    ) -> LLMReply:
        raise RuntimeError(
            "External LLM adapter is disabled (LLM_PROVIDER=none). "
            "Use the deterministic Genie agent or configure LLM_PROVIDER/LLM_API_KEY."
        )


class OpenAICompatibleLLMAdapter:
    """Optional adapter for OpenAI / Groq / OpenRouter / Gemini OpenAI-compat APIs."""

    def __init__(self, *, api_key: str, base_url: str, model: str, provider_name: str) -> None:
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.provider_name = provider_name

    async def complete(
        self,
        *,
        system_prompt: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
    ) -> LLMReply:
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": [{"role": "system", "content": system_prompt}, *messages],
            "temperature": 0.1,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"

        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.post(
                f"{self.base_url}/chat/completions", json=payload, headers=headers
            )
            resp.raise_for_status()
            data = resp.json()

        choice = data["choices"][0]["message"]
        tool_calls = choice.get("tool_calls") or []
        return LLMReply(
            text=choice.get("content") or "",
            tool_calls=tool_calls,
            estimated_cost_usd=0.0,
            model=self.model,
        )


def build_llm_adapter(settings: Settings | None = None) -> LLMAdapter:
    cfg = settings or get_settings()
    if cfg.llm_provider in ("", "none", "deterministic") or not cfg.llm_api_key:
        return DisabledLLMAdapter()

    default_urls = {
        "openai": "https://api.openai.com/v1",
        "groq": "https://api.groq.com/openai/v1",
        "openrouter": "https://openrouter.ai/api/v1",
        "gemini": "https://generativelanguage.googleapis.com/v1beta/openai",
    }
    base_url = cfg.llm_base_url or default_urls.get(cfg.llm_provider, "")
    if not base_url or not cfg.llm_model:
        return DisabledLLMAdapter()

    return OpenAICompatibleLLMAdapter(
        api_key=cfg.llm_api_key,
        base_url=base_url,
        model=cfg.llm_model,
        provider_name=cfg.llm_provider,
    )
