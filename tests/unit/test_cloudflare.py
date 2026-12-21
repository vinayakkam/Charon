from __future__ import annotations

import json
from datetime import UTC, datetime

import httpx
import pytest

from charon.integrations.embeddings import (
    CloudflareEmbeddings,
    DocumentText,
    EmbeddingError,
    EmbeddingQuotaExhaustedError,
    next_utc_midnight,
)


def client(
    handler: object, *, clock: datetime | None = None, dims: int = 4
) -> CloudflareEmbeddings:
    return CloudflareEmbeddings(
        account_id="acct", api_token="tok", model="@cf/google/embeddinggemma-2", dimensions=dims,
        batch_size=2, max_retries=1, timeout_seconds=5,
        transport=httpx.MockTransport(handler),  # type: ignore[arg-type]
        clock=(lambda: clock) if clock else (lambda: datetime(2026, 12, 19, 10, tzinfo=UTC)),
    )  # fmt: skip


async def test_request_shape_prompts_and_batching() -> None:
    bodies: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer tok"
        assert request.url.path.endswith("/accounts/acct/ai/run/@cf/google/embeddinggemma-2")
        body = json.loads(request.content)
        bodies.append(body)
        data = [{"embedding": [0.1, 0.2, 0.3, 0.4]} for _ in body["input"]]
        return httpx.Response(200, json={"result": {"data": data}, "success": True})

    embeddings = client(handler)
    vectors = await embeddings.embed_documents(
        [DocumentText("a", "README"), DocumentText("b"), DocumentText("c")]
    )
    assert len(vectors) == 3 and len(bodies) == 2  # batches of 2
    assert bodies[0]["input"] == ["title: README | text: a", "title: none | text: b"]
    assert bodies[0]["dimensions"] == 4
    query = await embeddings.embed_query("who owns the digest?")
    assert len(query) == 4
    assert bodies[-1]["input"] == ["task: question answering | query: who owns the digest?"]
    await embeddings.aclose()


async def test_bge_style_response_is_accepted() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"result": {"shape": [1, 4], "data": [[1, 2, 3, 4]]},
                                         "success": True})  # fmt: skip

    assert await client(handler).embed_query("q") == [1.0, 2.0, 3.0, 4.0]


async def test_wrong_size_is_rejected() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"result": {"data": [{"embedding": [1, 2]}]}})

    with pytest.raises(EmbeddingError, match="Expected 4-dim"):
        await client(handler).embed_query("q")


async def test_daily_allowance_pauses_until_midnight_utc() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(429, text="You have used up your daily free allocation of neurons")

    embeddings = client(handler)
    with pytest.raises(EmbeddingQuotaExhaustedError) as caught:
        await embeddings.embed_query("q")
    assert caught.value.resume_at == datetime(2026, 12, 20, 0, 1, tzinfo=UTC)
    with pytest.raises(EmbeddingQuotaExhaustedError):
        await embeddings.embed_query("again")
    assert calls == 1  # paused: no second request


def test_next_utc_midnight() -> None:
    assert next_utc_midnight(datetime(2026, 12, 19, 23, 59, tzinfo=UTC)) == datetime(
        2026, 12, 20, 0, 1, tzinfo=UTC
    )
