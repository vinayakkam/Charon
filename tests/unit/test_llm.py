from __future__ import annotations

import json
from datetime import UTC, datetime

import httpx
import pytest

from charon.integrations.embeddings import (
    EmbeddingQuotaExhaustedError,
    GeminiEmbeddings,
    next_quota_reset,
)
from charon.integrations.llm import (
    ChatRequest,
    ChatResult,
    ChatUnavailableError,
    FallbackChat,
    GroqChat,
)
from charon.integrations.ratelimit import RequestPacer

REQUEST = ChatRequest(system="Answer from context.", user="Who owns the digest?")


class FakeProvider:
    def __init__(self, name: str, *, fail: bool = False, available: bool = True) -> None:
        self.name = name
        self.model = f"{name}-model"
        self.fail = fail
        self._available = available
        self.calls = 0

    @property
    def available(self) -> bool:
        return self._available

    async def complete(self, request: ChatRequest) -> ChatResult:
        self.calls += 1
        if self.fail:
            raise ChatUnavailableError(f"{self.name} 429")
        return ChatResult(text=f"answer from {self.name}", provider=self.name, model=self.model)


async def test_primary_answers_when_healthy() -> None:
    gemini, groq = FakeProvider("gemini"), FakeProvider("groq")
    chat = FallbackChat([gemini, groq])
    result = await chat.complete(REQUEST)
    assert result.provider == "gemini"
    assert groq.calls == 0
    assert chat.stats.fallbacks == 0


async def test_falls_back_to_groq_when_gemini_fails() -> None:
    gemini, groq = FakeProvider("gemini", fail=True), FakeProvider("groq")
    chat = FallbackChat([gemini, groq])
    result = await chat.complete(REQUEST)
    assert result.provider == "groq"
    assert chat.stats.fallbacks == 1
    assert chat.stats.answered == {"groq": 1}


async def test_paused_provider_is_skipped_without_a_call() -> None:
    gemini, groq = FakeProvider("gemini", available=False), FakeProvider("groq")
    result = await FallbackChat([gemini, groq]).complete(REQUEST)
    assert result.provider == "groq"
    assert gemini.calls == 0


async def test_all_providers_down_raises_with_reasons() -> None:
    chat = FallbackChat([FakeProvider("gemini", fail=True), FakeProvider("groq", fail=True)])
    with pytest.raises(ChatUnavailableError, match="gemini: gemini 429; groq: groq 429"):
        await chat.complete(REQUEST)
    assert chat.stats.failures == 1


def test_chain_label() -> None:
    assert FallbackChat([FakeProvider("gemini"), FakeProvider("groq")]).chain == "Gemini → Groq"


# --- Groq over HTTP -------------------------------------------------------------


def _groq(handler: object) -> GroqChat:
    return GroqChat(
        api_key="k",
        model="openai/gpt-oss-120b",
        timeout_seconds=5,
        transport=httpx.MockTransport(handler),  # type: ignore[arg-type]
    )


async def test_groq_request_shape_and_answer() -> None:
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["auth"] = request.headers["authorization"]
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"choices": [{"message": {"content": " PR #42. "}}]})

    groq = _groq(handler)
    result = await groq.complete(REQUEST)
    assert result.text == "PR #42."
    assert seen["auth"] == "Bearer k"
    body = seen["body"]
    assert isinstance(body, dict)
    assert body["model"] == "openai/gpt-oss-120b"
    assert [m["role"] for m in body["messages"]] == ["system", "user"]
    assert "response_format" not in body
    await groq.aclose()


async def test_groq_structured_output_uses_strict_schema() -> None:
    schema = {"type": "object", "properties": {"x": {"type": "string"}}, "required": ["x"],
              "additionalProperties": False}  # fmt: skip
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"x": "y"}'}}]})

    groq = _groq(handler)
    result = await groq.complete(ChatRequest("s", "u", json_schema=schema, schema_name="thing"))
    assert result.json() == {"x": "y"}
    fmt = seen["response_format"]
    assert isinstance(fmt, dict)
    assert fmt["type"] == "json_schema"
    assert fmt["json_schema"] == {"name": "thing", "strict": True, "schema": schema}
    await groq.aclose()


@pytest.mark.parametrize("status", [429, 500, 503])
async def test_groq_errors_become_unavailable(status: int) -> None:
    groq = _groq(lambda r: httpx.Response(status, json={}))
    with pytest.raises(ChatUnavailableError, match=str(status)):
        await groq.complete(REQUEST)
    await groq.aclose()


async def test_groq_malformed_response() -> None:
    groq = _groq(lambda r: httpx.Response(200, json={"choices": []}))
    with pytest.raises(ChatUnavailableError, match="unexpected"):
        await groq.complete(REQUEST)
    await groq.aclose()


# --- Gemini daily quota pause -----------------------------------------------------


def test_quota_resets_at_midnight_pacific() -> None:
    # 18:00 UTC on 19 Dec = 10:00 PST; next reset 00:05 PST 20 Dec = 08:05 UTC
    reset = next_quota_reset(datetime(2026, 12, 19, 18, 0, tzinfo=UTC))
    assert reset == datetime(2026, 12, 20, 8, 5, tzinfo=UTC)


async def test_paused_embeddings_make_no_call_until_reset() -> None:
    now = [datetime(2026, 12, 19, 18, 0, tzinfo=UTC)]
    embeddings = GeminiEmbeddings(
        api_key="k", model="m", dimensions=768, batch_size=50, pacer=RequestPacer(600),
        max_retries=0, timeout_seconds=5, clock=lambda: now[0],
    )  # fmt: skip
    embeddings.paused_until = next_quota_reset(now[0])
    with pytest.raises(EmbeddingQuotaExhaustedError) as caught:
        await embeddings.embed_query("anything")  # would hit the network if not paused
    assert caught.value.resume_at == embeddings.paused_until


# --- OpenRouter ---------------------------------------------------------------------

from charon.integrations.llm import OPENROUTER_URL, OpenRouterChat  # noqa: E402


async def test_openrouter_url_headers_and_answer() -> None:
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["title"] = request.headers.get("x-openrouter-title")
        seen["model"] = json.loads(request.content)["model"]
        return httpx.Response(200, json={"choices": [{"message": {"content": "Monday 10:00."}}]})

    chat = OpenRouterChat(
        api_key="k", model="openrouter/free", timeout_seconds=5,
        transport=httpx.MockTransport(handler),
    )  # fmt: skip
    result = await chat.complete(REQUEST)
    assert result.provider == "openrouter"
    assert result.text == "Monday 10:00."
    assert seen == {"url": OPENROUTER_URL, "title": "Charon", "model": "openrouter/free"}
    await chat.aclose()


async def test_three_provider_chain_reaches_openrouter() -> None:
    chat = FallbackChat(
        [
            FakeProvider("gemini", fail=True),
            FakeProvider("groq", fail=True),
            FakeProvider("openrouter"),
        ]
    )
    result = await chat.complete(REQUEST)
    assert result.provider == "openrouter"
    assert chat.chain == "Gemini → Groq → OpenRouter"


async def test_reasoning_controls_and_headroom_are_sent() -> None:
    from charon.integrations.llm import THINKING_HEADROOM

    bodies: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    transport = httpx.MockTransport(handler)
    for chat in (
        GroqChat(api_key="k", model="openai/gpt-oss-120b", timeout_seconds=5, transport=transport),
        GroqChat(api_key="k", model="llama-3.3-70b-versatile", timeout_seconds=5,
                 transport=transport),
        OpenRouterChat(api_key="k", model="openrouter/free", timeout_seconds=5,
                       transport=transport),
    ):  # fmt: skip
        await chat.complete(ChatRequest("s", "u", max_tokens=350))
        await chat.aclose()

    gpt_oss, llama, openrouter = bodies
    assert gpt_oss["reasoning_effort"] == "low" and gpt_oss["include_reasoning"] is False
    assert "reasoning_effort" not in llama  # Groq rejects it for non-reasoning models
    assert openrouter["reasoning"] == {"effort": "low", "exclude": True}
    assert all(b["max_completion_tokens"] == 350 + THINKING_HEADROOM for b in bodies)
