import math
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass

import httpx

from app.core.config import Settings


@dataclass
class LLMResponse:
    text: str
    provider: str
    model: str
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    latency_ms: int
    cached: bool = False
    fallback_triggered: bool = False
    safe_mode: bool = False


def estimate_tokens(text: str) -> int:
    """Deterministic lightweight token estimator (~4 chars/token)."""
    if not text:
        return 0
    return max(1, math.ceil(len(text) / 4))


class LLMProviderError(RuntimeError):
    """Raised when a provider fails, times out, or returns an invalid payload."""

    def __init__(self, provider: str, message: str) -> None:
        super().__init__(f"[{provider}] {message}")
        self.provider = provider
        self.message = message


class BaseLLMProvider(ABC):
    name: str
    model: str
    timeout_seconds: float

    @abstractmethod
    def is_configured(self) -> bool:
        raise NotImplementedError

    @abstractmethod
    async def generate(
        self,
        *,
        system_prompt: str,
        user_message: str,
        history: list[dict[str, str]] | None = None,
        max_tokens: int = 512,
        temperature: float = 0.2,
    ) -> LLMResponse:
        raise NotImplementedError


class GeminiProvider(BaseLLMProvider):
    """Primary provider: Google Gemini REST API."""

    def __init__(self, settings: Settings) -> None:
        self.name = "gemini"
        self.api_key = settings.gemini_api_key
        self.model = settings.gemini_model
        self.base_url = settings.gemini_base_url.rstrip("/")
        self.timeout_seconds = settings.llm_timeout_seconds

    def is_configured(self) -> bool:
        return bool(self.api_key)

    async def generate(
        self,
        *,
        system_prompt: str,
        user_message: str,
        history: list[dict[str, str]] | None = None,
        max_tokens: int = 512,
        temperature: float = 0.2,
    ) -> LLMResponse:
        if not self.api_key:
            raise LLMProviderError(self.name, "GEMINI_API_KEY not configured")

        contents: list[dict] = []
        for turn in history or []:
            role = "model" if turn["role"] == "assistant" else "user"
            contents.append({"role": role, "parts": [{"text": turn["content"]}]})
        contents.append({"role": "user", "parts": [{"text": user_message}]})

        payload = {
            "system_instruction": {"parts": [{"text": system_prompt}]},
            "contents": contents,
            "generationConfig": {
                "maxOutputTokens": max_tokens,
                "temperature": temperature,
            },
        }
        url = f"{self.base_url}/models/{self.model}:generateContent"
        start = time.perf_counter()
        async with httpx.AsyncClient(timeout=httpx.Timeout(self.timeout_seconds)) as client:
            resp = await client.post(
                url,
                headers={"x-goog-api-key": self.api_key},
                json=payload,
            )
        latency_ms = int((time.perf_counter() - start) * 1000)

        if resp.status_code >= 400:
            raise LLMProviderError(self.name, f"HTTP {resp.status_code}: {resp.text[:200]}")

        data = resp.json()
        candidates = data.get("candidates") or []
        if not candidates:
            raise LLMProviderError(self.name, "No candidates returned")

        parts = (candidates[0].get("content") or {}).get("parts") or []
        text = "".join(p.get("text", "") for p in parts).strip()
        if not text:
            raise LLMProviderError(self.name, "Empty completion text")

        usage = data.get("usageMetadata") or {}
        prompt_tok = int(usage.get("promptTokenCount") or estimate_tokens(system_prompt + user_message))
        comp_tok = int(usage.get("candidatesTokenCount") or estimate_tokens(text))
        total_tok = int(usage.get("totalTokenCount") or (prompt_tok + comp_tok))

        return LLMResponse(
            text=text,
            provider=self.name,
            model=self.model,
            prompt_tokens=prompt_tok,
            completion_tokens=comp_tok,
            total_tokens=total_tok,
            latency_ms=latency_ms,
        )


class OpenAICompatibleProvider(BaseLLMProvider):
    """Used for Groq (backup 1) and OpenAI / OpenRouter (backup 2)."""

    def __init__(
        self,
        *,
        name: str,
        api_key: str | None,
        model: str,
        base_url: str,
        timeout_seconds: float,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        self.name = name
        self.api_key = api_key
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds
        self.extra_headers = extra_headers or {}

    def is_configured(self) -> bool:
        return bool(self.api_key)

    async def generate(
        self,
        *,
        system_prompt: str,
        user_message: str,
        history: list[dict[str, str]] | None = None,
        max_tokens: int = 512,
        temperature: float = 0.2,
    ) -> LLMResponse:
        if not self.api_key:
            raise LLMProviderError(self.name, f"{self.name.upper()} API key not configured")

        messages: list[dict[str, str]] = [{"role": "system", "content": system_prompt}]
        for turn in history or []:
            messages.append({"role": turn["role"], "content": turn["content"]})
        messages.append({"role": "user", "content": user_message})

        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            **self.extra_headers,
        }
        payload = {
            "model": self.model,
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
        }

        url = f"{self.base_url}/chat/completions"
        start = time.perf_counter()
        async with httpx.AsyncClient(timeout=httpx.Timeout(self.timeout_seconds)) as client:
            resp = await client.post(url, headers=headers, json=payload)
        latency_ms = int((time.perf_counter() - start) * 1000)

        if resp.status_code >= 400:
            raise LLMProviderError(self.name, f"HTTP {resp.status_code}: {resp.text[:200]}")

        data = resp.json()
        choices = data.get("choices") or []
        if not choices:
            raise LLMProviderError(self.name, "No choices returned")

        text = ((choices[0].get("message") or {}).get("content") or "").strip()
        if not text:
            raise LLMProviderError(self.name, "Empty completion text")

        usage = data.get("usage") or {}
        prompt_tok = int(usage.get("prompt_tokens") or estimate_tokens(system_prompt + user_message))
        comp_tok = int(usage.get("completion_tokens") or estimate_tokens(text))
        total_tok = int(usage.get("total_tokens") or (prompt_tok + comp_tok))

        return LLMResponse(
            text=text,
            provider=self.name,
            model=self.model,
            prompt_tokens=prompt_tok,
            completion_tokens=comp_tok,
            total_tokens=total_tok,
            latency_ms=latency_ms,
        )


def build_default_providers(settings: Settings) -> list[BaseLLMProvider]:
    """Build ordered sequential provider list: Gemini -> Groq -> OpenAI/OpenRouter."""
    providers: list[BaseLLMProvider] = [
        GeminiProvider(settings),
        OpenAICompatibleProvider(
            name="groq",
            api_key=settings.groq_api_key,
            model=settings.groq_model,
            base_url=settings.groq_base_url,
            timeout_seconds=settings.llm_timeout_seconds,
        ),
    ]

    if settings.openai_api_key:
        providers.append(
            OpenAICompatibleProvider(
                name="openai",
                api_key=settings.openai_api_key,
                model=settings.openai_model,
                base_url=settings.openai_base_url,
                timeout_seconds=settings.llm_timeout_seconds,
            )
        )
    else:
        providers.append(
            OpenAICompatibleProvider(
                name="openrouter",
                api_key=settings.openrouter_api_key,
                model=settings.openrouter_model,
                base_url=settings.openrouter_base_url,
                timeout_seconds=settings.llm_timeout_seconds,
                extra_headers={"X-Title": settings.app_name},
            )
        )

    return providers
