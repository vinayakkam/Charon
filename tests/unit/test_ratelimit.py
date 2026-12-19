from __future__ import annotations

import httpx
import pytest
from google.genai import errors

from charon.integrations.embeddings import (
    DocumentText,
    _is_retryable,
    document_prompt,
    query_prompt,
)
from charon.integrations.ratelimit import RequestPacer, backoff_seconds, with_retries


async def _no_sleep(_: float) -> None:
    return None


async def test_retries_then_succeeds() -> None:
    calls = 0

    async def flaky() -> str:
        nonlocal calls
        calls += 1
        if calls < 3:
            raise TimeoutError
        return "ok"

    result = await with_retries(
        flaky, is_retryable=lambda e: isinstance(e, TimeoutError), max_retries=5, sleep=_no_sleep
    )
    assert result == "ok"
    assert calls == 3


async def test_gives_up_after_max_retries() -> None:
    async def always_fails() -> None:
        raise TimeoutError

    with pytest.raises(TimeoutError):
        await with_retries(
            always_fails, is_retryable=lambda e: True, max_retries=2, sleep=_no_sleep
        )


async def test_non_retryable_raises_immediately() -> None:
    calls = 0

    async def bad_request() -> None:
        nonlocal calls
        calls += 1
        raise ValueError

    with pytest.raises(ValueError):
        await with_retries(
            bad_request, is_retryable=lambda e: False, max_retries=5, sleep=_no_sleep
        )
    assert calls == 1


def test_backoff_grows_and_caps() -> None:
    for attempt in range(10):
        assert 0 <= backoff_seconds(attempt) <= 60


async def test_pacer_spaces_requests() -> None:
    now = [0.0]
    sleeps: list[float] = []

    def clock() -> float:
        return now[0]

    pacer = RequestPacer(60, clock=clock)  # one per second

    import asyncio

    original = asyncio.sleep

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += seconds

    asyncio.sleep = fake_sleep  # type: ignore[assignment]
    try:
        for _ in range(3):
            await pacer.wait()
    finally:
        asyncio.sleep = original
    assert sleeps == [1.0, 1.0]


def test_retryable_classification() -> None:
    rate_limited = errors.ClientError(429, {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED"}})
    bad_key = errors.ClientError(400, {"error": {"code": 400, "status": "INVALID_ARGUMENT"}})
    server = errors.ServerError(503, {"error": {"code": 503, "status": "UNAVAILABLE"}})
    assert _is_retryable(rate_limited)
    assert _is_retryable(server)
    assert not _is_retryable(bad_key)
    assert _is_retryable(httpx.ConnectTimeout("slow"))
    assert not _is_retryable(ValueError())


def test_gemini_embedding_2_prompt_format() -> None:
    assert document_prompt(DocumentText("body", "README | setup")) == (
        "title: README / setup | text: body"
    )
    assert document_prompt(DocumentText("body")) == "title: none | text: body"
    assert query_prompt("who owns the digest?") == (
        "task: question answering | query: who owns the digest?"
    )


# --- Gemini 429 handling ---------------------------------------------------------

from charon.integrations.embeddings import is_daily_quota, quota_ids, retry_delay  # noqa: E402


def _quota_error(quota_id: str, delay: str | None) -> errors.ClientError:
    details: list[dict[str, object]] = [
        {
            "@type": "type.googleapis.com/google.rpc.QuotaFailure",
            "violations": [{"quotaMetric": "m", "quotaId": quota_id}],
        }
    ]
    if delay:
        details.append({"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": delay})
    body = {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED", "details": details}}
    return errors.ClientError(429, body)


def test_per_minute_quota_waits_as_told() -> None:
    exc = _quota_error("EmbedContentRequestsPerMinutePerProjectPerModel-FreeTier", "37s")
    assert quota_ids(exc) == ["EmbedContentRequestsPerMinutePerProjectPerModel-FreeTier"]
    assert retry_delay(exc, 0) == 38.0
    assert _is_retryable(exc)


def test_short_retry_delay_is_floored_and_long_capped() -> None:
    assert retry_delay(_quota_error("PerMinute", "2s"), 0) == 20.0
    assert retry_delay(_quota_error("PerMinute", "600s"), 0) == 90.0


def test_missing_retry_info_grows_per_attempt() -> None:
    exc = _quota_error("PerMinute", None)
    assert retry_delay(exc, 0) == 20.0
    assert retry_delay(exc, 2) == 60.0


def test_daily_quota_is_not_retried() -> None:
    exc = _quota_error("EmbedContentRequestsPerDayPerProjectPerModel-FreeTier", "3600s")
    assert is_daily_quota(exc)
    assert not _is_retryable(exc)


def test_server_errors_use_normal_backoff() -> None:
    server = errors.ServerError(503, {"error": {"code": 503, "status": "UNAVAILABLE"}})
    assert retry_delay(server, 0) is None
