"""Real LLM adapters (OpenAI, Anthropic, Gemini, Grok) with template fallback."""

import json
import os
import urllib.request
from typing import Any, Callable, Dict, Optional
from urllib.error import HTTPError, URLError

from model_adapter import DefaultTemplateAdapter

USER_AGENT = "HandlOS/1.0"

# Current model versions, overridable per provider via env (never a secret).
PROVIDER_MODEL_ENV = {
    "openai": "HANDL_MODEL_OPENAI",
    "anthropic": "HANDL_MODEL_ANTHROPIC",
    "gemini": "HANDL_MODEL_GEMINI",
    "grok": "HANDL_MODEL_GROK",
}
DEFAULT_PROVIDER_MODELS = {
    "openai": "gpt-4.1-mini",
    "anthropic": "claude-haiku-4-5",
    "gemini": "gemini-2.5-flash",
    "grok": "grok-3",
}
# Membership set + fallback defaults. Prefer default_model() so env wins.
PROVIDER_MODELS = DEFAULT_PROVIDER_MODELS


def default_model(provider: str) -> str:
    """Resolved model id for a provider: env override, else the current default."""
    p = (provider or "").lower()
    if p not in DEFAULT_PROVIDER_MODELS:
        return ""
    env_name = PROVIDER_MODEL_ENV[p]
    return (os.environ.get(env_name) or "").strip() or DEFAULT_PROVIDER_MODELS[p]


class HttpModelAdapter:
    """Calls the user's own model API. Falls back to templates on any failure."""

    def __init__(self, provider: str, api_key: str, model_id: str = "") -> None:
        self.provider = (provider or "").lower()
        self.api_key = api_key or ""
        self.model_id = model_id or default_model(self.provider)
        self._fallback = DefaultTemplateAdapter()

    @property
    def ready(self) -> bool:
        return bool(self.api_key) and self.provider in PROVIDER_MODELS

    def complete(self, prompt: str, system: str = "") -> str:
        """Free-form completion for Relay. Raises on failure."""
        if self.provider == "anthropic":
            return self._anthropic(prompt, system)
        if self.provider == "gemini":
            return self._gemini(prompt, system)
        return self._openai_compatible(prompt, system)

    def generate_draft(self, task_type: str, context: Dict[str, Any], language: str = "en") -> str:
        if not self.ready:
            return self._fallback.generate_draft(task_type, context, language)
        name = context.get("customer_name", "the homeowner")
        lang_line = "Reply in Spanish." if language == "es" else "Reply in English."
        try:
            from industry_packs import system_prompt as _sp
            system = _sp(context.get("industry_pack", ""), language)
        except ImportError:
            system = (
                "You write short, warm solar-sales follow-up emails. "
                "Always end with: Estimates are preliminary and subject to site survey, utility, and AHJ approval. "
                + lang_line
            )
        prompt = (
            f"Write a concise follow-up email for task '{task_type}' to {name}. "
            "No subject line. Two or three sentences."
        )
        try:
            text = self.complete(prompt, system).strip()
            if text and "subject to site survey" in text.lower():
                return text[:1200]
            if text:
                return (text + " Estimates are preliminary and subject to site survey, utility, and AHJ approval.")[:1200]
        except Exception:
            pass
        return self._fallback.generate_draft(task_type, context, language)

    def _headers(self, extra: Dict[str, str]) -> Dict[str, str]:
        h = {"Content-Type": "application/json", "User-Agent": USER_AGENT}
        h.update(extra)
        return h

    def _openai_compatible(self, prompt: str, system: str) -> str:
        base = {
            "openai": "https://api.openai.com/v1/chat/completions",
            "grok": "https://api.x.ai/v1/chat/completions",
        }[self.provider]
        payload = {
            "model": self.model_id,
            "messages": (
                ([{"role": "system", "content": system}] if system else [])
                + [{"role": "user", "content": prompt}]
            ),
            "max_tokens": 400,
        }
        req = urllib.request.Request(
            base,
            data=json.dumps(payload).encode("utf-8"),
            headers=self._headers({"Authorization": f"Bearer {self.api_key}"}),
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=25) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return data["choices"][0]["message"]["content"]

    def _anthropic(self, prompt: str, system: str) -> str:
        payload = {
            "model": self.model_id,
            "max_tokens": 400,
            "messages": [{"role": "user", "content": prompt}],
        }
        if system:
            payload["system"] = system
        req = urllib.request.Request(
            "https://api.anthropic.com/v1/messages",
            data=json.dumps(payload).encode("utf-8"),
            headers=self._headers({
                "x-api-key": self.api_key,
                "anthropic-version": "2023-06-01",
            }),
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=25) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return data["content"][0]["text"]

    def _gemini(self, prompt: str, system: str) -> str:
        parts = []
        if system:
            parts.append({"text": system})
        parts.append({"text": prompt})
        payload = {"contents": [{"parts": parts}]}
        # Key travels in the x-goog-api-key header — never in the URL query string.
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/{self.model_id}:generateContent"
        )
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers=self._headers({"x-goog-api-key": self.api_key}),
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=25) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return data["candidates"][0]["content"]["parts"][0]["text"]


class CreditBoundedAdapter:
    """Wraps a platform-key LLM adapter: one credit per call, blocked at zero.

    The charge callback raises when the pool is exhausted. `complete` surfaces
    that as a hard block; `generate_draft` falls back to the templates instead
    of inventing text or spending a credit it cannot charge.
    """

    def __init__(self, inner: HttpModelAdapter, charge: Callable[[], Any]) -> None:
        self.inner = inner
        self.charge = charge

    @property
    def ready(self) -> bool:
        return self.inner.ready

    @property
    def model_id(self) -> str:
        return self.inner.model_id

    @property
    def provider(self) -> str:
        return self.inner.provider

    def complete(self, prompt: str, system: str = "") -> str:
        self.charge()
        return self.inner.complete(prompt, system)

    def generate_draft(self, task_type: str, context: Dict[str, Any], language: str = "en") -> str:
        if not self.inner.ready:
            return self.inner.generate_draft(task_type, context, language)
        try:
            self.charge()
        except Exception:
            return self.inner._fallback.generate_draft(task_type, context, language)
        return self.inner.generate_draft(task_type, context, language)


def adapter_for(provider: str, api_key: str, model_id: str = "") -> HttpModelAdapter:
    return HttpModelAdapter(provider, api_key, model_id)
