"""Real HTTP LLM adapters for Anthropic, OpenAI, Gemini, and OpenAI-compatible (Ollama/vLLM/DeepSeek/Qwen)."""

from __future__ import annotations

import os
from typing import Any

import httpx

from trading_firm.config import RoleModelConfig
from trading_firm.llm.base import LLMClient, LLMResponse
from trading_firm.llm.mock import MockLLMClient


class HTTPLLMClient:
    """Lightweight REST client avoiding heavy SDK lock-in while tracking tokens & USD cost."""

    def __init__(self, role_cfg: RoleModelConfig, timeout_seconds: float = 45.0) -> None:
        self.role_cfg = role_cfg
        self.timeout_seconds = timeout_seconds

    def _cost(self, tokens_in: int, tokens_out: int) -> float:
        return round(
            (tokens_in / 1000.0) * self.role_cfg.cost_per_1k_input_usd
            + (tokens_out / 1000.0) * self.role_cfg.cost_per_1k_output_usd,
            6,
        )

    def generate(
        self,
        *,
        role: str,
        system_prompt: str,
        user_prompt: str,
        context: dict[str, Any] | None = None,
    ) -> LLMResponse:
        provider = self.role_cfg.provider
        if provider == "anthropic":
            return self._call_anthropic(system_prompt, user_prompt)
        if provider in {"openai", "openai_compat"}:
            return self._call_openai_compat(system_prompt, user_prompt, is_compat=(provider == "openai_compat"))
        if provider == "gemini":
            return self._call_gemini(system_prompt, user_prompt)
        return MockLLMClient(self.role_cfg).generate(
            role=role, system_prompt=system_prompt, user_prompt=user_prompt, context=context
        )

    def _call_anthropic(self, system_prompt: str, user_prompt: str) -> LLMResponse:
        key = os.environ.get("ANTHROPIC_API_KEY", "")
        if not key:
            raise RuntimeError("ANTHROPIC_API_KEY not set — switch provider to 'mock' or configure .env")
        resp = httpx.post(
            "https://api.anthropic.com/v1/messages",
            headers={
                "x-api-key": key,
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            },
            json={
                "model": self.role_cfg.model,
                "max_tokens": 1024,
                "temperature": self.role_cfg.temperature,
                "system": system_prompt,
                "messages": [{"role": "user", "content": user_prompt}],
            },
            timeout=self.timeout_seconds,
        )
        resp.raise_for_status()
        data = resp.json()
        text = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")
        usage = data.get("usage", {})
        tin = int(usage.get("input_tokens", 0))
        tout = int(usage.get("output_tokens", 0))
        return LLMResponse(
            text=text, model=self.role_cfg.model, provider="anthropic",
            tokens_in=tin, tokens_out=tout, cost_usd=self._cost(tin, tout),
        )

    def _call_openai_compat(self, system_prompt: str, user_prompt: str, *, is_compat: bool) -> LLMResponse:
        if is_compat:
            base = os.environ.get("OPENAI_COMPAT_BASE_URL", "http://localhost:11434/v1").rstrip("/")
            key = os.environ.get("OPENAI_COMPAT_API_KEY", "local")
        else:
            base = "https://api.openai.com/v1"
            key = os.environ.get("OPENAI_API_KEY", "")
            if not key:
                raise RuntimeError("OPENAI_API_KEY not set — switch provider to 'mock' or configure .env")
        resp = httpx.post(
            f"{base}/chat/completions",
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
            json={
                "model": self.role_cfg.model,
                "temperature": self.role_cfg.temperature,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
            },
            timeout=self.timeout_seconds,
        )
        resp.raise_for_status()
        data = resp.json()
        text = data["choices"][0]["message"]["content"]
        usage = data.get("usage", {})
        tin = int(usage.get("prompt_tokens", 0))
        tout = int(usage.get("completion_tokens", 0))
        return LLMResponse(
            text=text, model=self.role_cfg.model,
            provider="openai_compat" if is_compat else "openai",
            tokens_in=tin, tokens_out=tout, cost_usd=self._cost(tin, tout),
        )

    def _call_gemini(self, system_prompt: str, user_prompt: str) -> LLMResponse:
        key = os.environ.get("GEMINI_API_KEY", "")
        if not key:
            raise RuntimeError("GEMINI_API_KEY not set — switch provider to 'mock' or configure .env")
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{self.role_cfg.model}:generateContent?key={key}"
        )
        resp = httpx.post(
            url,
            json={
                "system_instruction": {"parts": [{"text": system_prompt}]},
                "contents": [{"parts": [{"text": user_prompt}]}],
                "generationConfig": {"temperature": self.role_cfg.temperature},
            },
            timeout=self.timeout_seconds,
        )
        resp.raise_for_status()
        data = resp.json()
        text = data["candidates"][0]["content"]["parts"][0]["text"]
        usage = data.get("usageMetadata", {})
        tin = int(usage.get("promptTokenCount", 0))
        tout = int(usage.get("candidatesTokenCount", 0))
        return LLMResponse(
            text=text, model=self.role_cfg.model, provider="gemini",
            tokens_in=tin, tokens_out=tout, cost_usd=self._cost(tin, tout),
        )


def build_llm_client(role_cfg: RoleModelConfig) -> LLMClient:
    if role_cfg.provider == "mock":
        return MockLLMClient(role_cfg)
    return HTTPLLMClient(role_cfg)
