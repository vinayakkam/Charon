"""Chat models for answers, summaries and extraction: Gemini first, then Groq, then
OpenRouter as fallbacks.

Interactive commands can't wait out a rate limit, so a primary that is limited,
over quota or failing hands the request straight to the next provider instead of
retrying. A daily quota pauses that provider until its reset, so later requests
skip it without spending a call.

Embeddings are NOT covered here: vectors from another model don't match the stored
ones, so search must use the same embedding model every time (see embeddings.py).
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol

import httpx
from google import genai
from google.genai import errors, types

from charon.integrations.embeddings import is_daily_quota, next_quota_reset
from charon.integrations.ratelimit import RequestPacer

log = logging.getLogger(__name__)

# Reasoning models spend hidden "thinking" tokens out of the same output budget as
# the answer. Without headroom a short budget is used up by thinking and the answer
# comes back empty, so every request gets this much extra room.
THINKING_HEADROOM = 1024

GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
DISPLAY_NAMES = {"gemini": "Gemini", "groq": "Groq", "openrouter": "OpenRouter"}


@dataclass(frozen=True)
class ChatRequest:
    system: str
    user: str
    temperature: float = 0.2
    max_tokens: int = 400
    json_schema: dict[str, Any] | None = None  # structured output when set
    schema_name: str = "result"


@dataclass(frozen=True)
class ChatResult:
    text: str
    provider: str
    model: str

    def json(self) -> Any:
        return json.loads(self.text)


class ChatUnavailableError(RuntimeError):
    """This provider can't answer right now (limit, quota, outage, bad response)."""


class ChatProvider(Protocol):
    name: str
    model: str

    @property
    def available(self) -> bool: ...

    async def complete(self, request: ChatRequest) -> ChatResult: ...


class GeminiChat:
    name = "gemini"

    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        pacer: RequestPacer,
        timeout_seconds: int,
        thinking_level: str | None = "low",
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.model = model
        self._thinking_level = thinking_level
        self._client = genai.Client(
            api_key=api_key, http_options=types.HttpOptions(timeout=timeout_seconds * 1000)
        )
        self._pacer = pacer
        self._clock = clock
        self.paused_until: datetime | None = None

    @property
    def available(self) -> bool:
        if self.paused_until and self._clock() >= self.paused_until:
            self.paused_until = None
        return self.paused_until is None

    async def complete(self, request: ChatRequest) -> ChatResult:
        if not self.available:
            raise ChatUnavailableError(f"Gemini paused until {self.paused_until}")
        config = types.GenerateContentConfig(
            system_instruction=request.system,
            temperature=request.temperature,
            max_output_tokens=request.max_tokens + THINKING_HEADROOM,
        )
        if self._thinking_level:
            # Short grounded answers don't need deep reasoning; low thinking keeps
            # /ask fast and avoids timeouts.
            config.thinking_config = types.ThinkingConfig(thinking_level=self._thinking_level)
        if request.json_schema is not None:
            config.response_mime_type = "application/json"
            config.response_json_schema = request.json_schema

        await self._pacer.wait()
        try:
            response = await self._client.aio.models.generate_content(
                model=self.model, contents=request.user, config=config
            )
        except errors.APIError as exc:
            if is_daily_quota(exc):
                self.paused_until = next_quota_reset(self._clock())
            raise ChatUnavailableError(f"Gemini {exc.code} {exc.status}") from exc
        except (httpx.TransportError, httpx.TimeoutException, TimeoutError) as exc:
            raise ChatUnavailableError(f"Gemini unreachable: {type(exc).__name__}") from exc

        text = (response.text or "").strip()
        if not text:
            raise ChatUnavailableError("Gemini returned an empty answer")
        return ChatResult(text=text, provider=self.name, model=self.model)


class OpenAICompatibleChat:
    """Any OpenAI-style /chat/completions API (Groq, OpenRouter), called with httpx."""

    def __init__(
        self,
        *,
        name: str,
        url: str,
        api_key: str,
        model: str,
        timeout_seconds: int,
        extra_headers: dict[str, str] | None = None,
        extra_body: dict[str, Any] | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.name = name
        self._extra_body = extra_body or {}
        self.model = model
        self._url = url
        self._http = httpx.AsyncClient(
            headers={"Authorization": f"Bearer {api_key}", **(extra_headers or {})},
            timeout=timeout_seconds,
            transport=transport,
        )

    @property
    def available(self) -> bool:
        return True

    async def aclose(self) -> None:
        await self._http.aclose()

    async def complete(self, request: ChatRequest) -> ChatResult:
        label = DISPLAY_NAMES.get(self.name, self.name.title())
        body: dict[str, Any] = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": request.system},
                {"role": "user", "content": request.user},
            ],
            "temperature": request.temperature,
            "max_completion_tokens": request.max_tokens + THINKING_HEADROOM,
            **self._extra_body,
        }
        if request.json_schema is not None:
            body["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": request.schema_name,
                    "strict": True,
                    "schema": request.json_schema,
                },
            }
        try:
            response = await self._http.post(self._url, json=body)
        except (httpx.TransportError, httpx.TimeoutException) as exc:
            raise ChatUnavailableError(f"{label} unreachable: {type(exc).__name__}") from exc
        if response.status_code != 200:
            raise ChatUnavailableError(f"{label} {response.status_code}")
        try:
            text = (response.json()["choices"][0]["message"]["content"] or "").strip()
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise ChatUnavailableError(f"{label} returned an unexpected response") from exc
        if not text:
            raise ChatUnavailableError(f"{label} returned an empty answer")
        return ChatResult(text=text, provider=self.name, model=self.model)


def GroqChat(  # noqa: N802 - reads like a class at call sites
    *,
    api_key: str,
    model: str,
    timeout_seconds: int,
    transport: httpx.AsyncBaseTransport | None = None,
) -> OpenAICompatibleChat:
    # Groq rejects reasoning_effort on models that don't support it, so only the
    # gpt-oss family gets it.
    extra = {"reasoning_effort": "low", "include_reasoning": False} if "gpt-oss" in model else {}
    return OpenAICompatibleChat(
        name="groq",
        url=GROQ_URL,
        api_key=api_key,
        model=model,
        timeout_seconds=timeout_seconds,
        extra_body=extra,
        transport=transport,
    )


def OpenRouterChat(  # noqa: N802
    *,
    api_key: str,
    model: str,
    timeout_seconds: int,
    transport: httpx.AsyncBaseTransport | None = None,
) -> OpenAICompatibleChat:
    return OpenAICompatibleChat(
        name="openrouter",
        url=OPENROUTER_URL,
        api_key=api_key,
        model=model,
        timeout_seconds=timeout_seconds,
        # Optional attribution headers OpenRouter documents for app listings.
        extra_headers={"X-OpenRouter-Title": "Charon", "X-Title": "Charon"},
        # OpenRouter's unified reasoning control; non-reasoning models ignore it.
        extra_body={"reasoning": {"effort": "low", "exclude": True}},
        transport=transport,
    )


@dataclass
class ChatStats:
    answered: dict[str, int] = field(default_factory=dict)
    fallbacks: int = 0
    failures: int = 0
    last_error: str | None = None


class FallbackChat:
    """Try providers in order; the first that answers wins."""

    def __init__(self, providers: Sequence[ChatProvider]) -> None:
        if not providers:
            raise ValueError("FallbackChat needs at least one provider")
        self.providers = list(providers)
        self.stats = ChatStats()

    @property
    def chain(self) -> str:
        return " → ".join(DISPLAY_NAMES.get(p.name, p.name.title()) for p in self.providers)

    async def complete(self, request: ChatRequest) -> ChatResult:
        reasons: list[str] = []
        for index, provider in enumerate(self.providers):
            if not provider.available:
                reasons.append(f"{provider.name}: paused")
                continue
            try:
                result = await provider.complete(request)
            except ChatUnavailableError as exc:
                reasons.append(f"{provider.name}: {exc}")
                log.warning("Chat via %s failed (%s); trying next provider", provider.name, exc)
                continue
            self.stats.answered[provider.name] = self.stats.answered.get(provider.name, 0) + 1
            if index > 0:
                self.stats.fallbacks += 1
            return result
        self.stats.failures += 1
        self.stats.last_error = "; ".join(reasons)
        raise ChatUnavailableError("No chat provider could answer: " + self.stats.last_error)
