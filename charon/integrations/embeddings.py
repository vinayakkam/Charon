"""Text → vector. One model for every source (CLAUDE.md non-negotiable #3).

`gemini-embedding-2` specifics (from Google's docs):
- The task goes in the text itself, not a `task_type` parameter. Documents are
  embedded as `title: … | text: …`, questions as `task: question answering | query: …`.
- Several texts in one request are merged into ONE vector unless each is wrapped in
  its own `Content`. We always wrap, and check the count that comes back.
- Vectors shorter than 3072 dims are already normalized by the API.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from typing import Protocol
from zoneinfo import ZoneInfo

import httpx
from google import genai
from google.genai import errors, types

from charon.integrations.ratelimit import RequestPacer, with_retries

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class DocumentText:
    text: str
    title: str | None = None


class EmbeddingProvider(Protocol):
    @property
    def dimensions(self) -> int: ...

    async def embed_documents(self, documents: Sequence[DocumentText]) -> list[list[float]]: ...

    async def embed_query(self, question: str) -> list[float]: ...


class EmbeddingError(RuntimeError):
    """The provider failed after retries, or returned something unusable."""


class EmbeddingQuotaExhaustedError(EmbeddingError):
    """The daily quota is used up. No calls are made until `resume_at`."""

    def __init__(self, resume_at: datetime) -> None:
        super().__init__(
            f"Gemini daily embedding quota used up; resumes {resume_at:%Y-%m-%d %H:%M} UTC"
        )
        self.resume_at = resume_at


PACIFIC = ZoneInfo("America/Los_Angeles")


def next_quota_reset(now: datetime) -> datetime:
    """Gemini's per-day quotas reset at midnight Pacific time."""
    local = now.astimezone(PACIFIC)
    midnight = datetime.combine(local.date() + timedelta(days=1), time(0, 5), PACIFIC)
    return midnight.astimezone(UTC)


def document_prompt(document: DocumentText) -> str:
    title = (document.title or "none").replace("|", "/").strip() or "none"
    return f"title: {title} | text: {document.text}"


def query_prompt(question: str) -> str:
    return f"task: question answering | query: {question}"


MIN_RATE_LIMIT_WAIT = 20.0  # free-tier per-minute quotas need most of a minute to refill
MAX_RATE_LIMIT_WAIT = 90.0


def _error_details(exc: errors.APIError) -> list[dict[str, object]]:
    body = exc.details if isinstance(exc.details, dict) else {}
    error = body.get("error", body)
    details = error.get("details", []) if isinstance(error, dict) else []
    return [d for d in details if isinstance(d, dict)]


def quota_ids(exc: errors.APIError) -> list[str]:
    """Which Gemini quotas were exceeded, e.g. '...RequestsPerMinute...-FreeTier'."""
    ids: list[str] = []
    for detail in _error_details(exc):
        violations = detail.get("violations")
        for violation in violations if isinstance(violations, list) else []:
            if isinstance(violation, dict) and violation.get("quotaId"):
                ids.append(str(violation["quotaId"]))
    return ids


def is_daily_quota(exc: BaseException) -> bool:
    return isinstance(exc, errors.ClientError) and any(
        "PerDay" in quota for quota in quota_ids(exc)
    )


def retry_delay(exc: BaseException, attempt: int) -> float | None:
    """Gemini's own RetryInfo delay for a 429, floored and capped."""
    if not isinstance(exc, errors.ClientError) or exc.code != 429:
        return None
    for detail in _error_details(exc):
        delay = detail.get("retryDelay")
        if isinstance(delay, str) and (match := re.fullmatch(r"([\d.]+)s", delay)):
            return min(MAX_RATE_LIMIT_WAIT, max(MIN_RATE_LIMIT_WAIT, float(match.group(1)) + 1))
    return min(MAX_RATE_LIMIT_WAIT, MIN_RATE_LIMIT_WAIT * (attempt + 1))


def _is_retryable(exc: BaseException) -> bool:
    if isinstance(exc, errors.ServerError):
        return True
    if isinstance(exc, errors.ClientError):
        # A daily quota won't refill by retrying; stop and resume on a later run.
        return exc.code == 429 and not is_daily_quota(exc)
    return isinstance(exc, httpx.TransportError | httpx.TimeoutException | TimeoutError)


class GeminiEmbeddings:
    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        dimensions: int,
        batch_size: int,
        pacer: RequestPacer,
        max_retries: int,
        timeout_seconds: int,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._client = genai.Client(
            api_key=api_key, http_options=types.HttpOptions(timeout=timeout_seconds * 1000)
        )
        self._model = model
        self._dimensions = dimensions
        self._batch_size = batch_size
        self._pacer = pacer
        self._max_retries = max_retries
        self._clock = clock
        self.paused_until: datetime | None = None

    @property
    def dimensions(self) -> int:
        return self._dimensions

    async def _embed_batch(self, prompts: Sequence[str]) -> list[list[float]]:
        if self.paused_until is not None:
            if self._clock() < self.paused_until:
                raise EmbeddingQuotaExhaustedError(self.paused_until)
            self.paused_until = None
        contents = [types.Content(parts=[types.Part.from_text(text=p)]) for p in prompts]
        config = types.EmbedContentConfig(output_dimensionality=self._dimensions)

        async def call() -> types.EmbedContentResponse:
            await self._pacer.wait()
            return await self._client.aio.models.embed_content(
                model=self._model, contents=contents, config=config
            )

        try:
            response = await with_retries(
                call,
                is_retryable=_is_retryable,
                max_retries=self._max_retries,
                delay_for=retry_delay,
            )
        except errors.APIError as exc:
            if is_daily_quota(exc):
                self.paused_until = next_quota_reset(self._clock())
                log.warning("Gemini daily quota used up; pausing until %s", self.paused_until)
                raise EmbeddingQuotaExhaustedError(self.paused_until) from exc
            quotas = ", ".join(quota_ids(exc)) or "unknown quota"
            detail = f" ({quotas})" if exc.code == 429 else ""
            raise EmbeddingError(
                f"Gemini embeddings failed: {exc.code} {exc.status}{detail}"
            ) from exc

        vectors = [list(e.values or []) for e in (response.embeddings or [])]
        if len(vectors) != len(prompts):
            raise EmbeddingError(f"Asked for {len(prompts)} embeddings, got {len(vectors)}")
        for vector in vectors:
            if len(vector) != self._dimensions:
                raise EmbeddingError(
                    f"Expected {self._dimensions}-dim vectors, got {len(vector)}. "
                    "EMBEDDING_DIMENSIONS must match the database column."
                )
        return vectors

    async def embed_documents(self, documents: Sequence[DocumentText]) -> list[list[float]]:
        prompts = [document_prompt(d) for d in documents]
        vectors: list[list[float]] = []
        for start in range(0, len(prompts), self._batch_size):
            vectors.extend(await self._embed_batch(prompts[start : start + self._batch_size]))
        return vectors

    async def embed_query(self, question: str) -> list[float]:
        [vector] = await self._embed_batch([query_prompt(question)])
        return vector


# --- Cloudflare Workers AI ------------------------------------------------------------

CLOUDFLARE_URL = "https://api.cloudflare.com/client/v4/accounts/{account}/ai/run/{model}"


def next_utc_midnight(now: datetime) -> datetime:
    """Workers AI's daily free allowance resets at 00:00 UTC."""
    return datetime.combine(now.astimezone(UTC).date() + timedelta(days=1), time(0, 1), UTC)


def _vectors_from(result: object) -> list[list[float]]:
    """Workers AI returns `{"data": [[...], ...]}` (BGE) or `{"data": [{"embedding": [...]}]}`
    (EmbeddingGemma); accept both."""
    data = result.get("data") if isinstance(result, dict) else None
    vectors: list[list[float]] = []
    for item in data if isinstance(data, list) else []:
        values = item.get("embedding") if isinstance(item, dict) else item
        if isinstance(values, list):
            vectors.append([float(v) for v in values])
    return vectors


class CloudflareEmbeddings:
    """Embeddings from Cloudflare Workers AI's REST API (EmbeddingGemma 2 by default).

    The free plan includes a daily allowance that covers far more than Charon needs; if it
    does run out, calls pause until it resets at midnight UTC.
    """

    def __init__(
        self,
        *,
        account_id: str,
        api_token: str,
        model: str,
        dimensions: int,
        batch_size: int,
        max_retries: int,
        timeout_seconds: int,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._url = CLOUDFLARE_URL.format(account=account_id, model=model)
        self._http = httpx.AsyncClient(
            headers={"Authorization": f"Bearer {api_token}"},
            timeout=timeout_seconds,
            transport=transport,
        )
        self._model = model
        self._dimensions = dimensions
        self._batch_size = batch_size
        self._max_retries = max_retries
        self._clock = clock
        self.paused_until: datetime | None = None

    @property
    def dimensions(self) -> int:
        return self._dimensions

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _embed_batch(self, prompts: Sequence[str]) -> list[list[float]]:
        if self.paused_until is not None:
            if self._clock() < self.paused_until:
                raise EmbeddingQuotaExhaustedError(self.paused_until)
            self.paused_until = None

        body: dict[str, object] = {"input": list(prompts)}
        if "embeddinggemma" in self._model:
            body["dimensions"] = self._dimensions

        async def call() -> httpx.Response:
            response = await self._http.post(self._url, json=body)
            if response.status_code == 429 or response.status_code >= 500:
                response.raise_for_status()  # retried below
            return response

        def retryable(exc: BaseException) -> bool:
            if isinstance(exc, httpx.HTTPStatusError):
                code = exc.response.status_code
                return code >= 500 or (code == 429 and not _daily_limit(exc.response))
            return isinstance(exc, httpx.TransportError | httpx.TimeoutException)

        try:
            response = await with_retries(
                call, is_retryable=retryable, max_retries=self._max_retries
            )
        except httpx.HTTPStatusError as exc:
            if _daily_limit(exc.response):
                self.paused_until = next_utc_midnight(self._clock())
                log.warning(
                    "Cloudflare daily allowance used up; pausing until %s", self.paused_until
                )
                raise EmbeddingQuotaExhaustedError(self.paused_until) from exc
            raise EmbeddingError(
                f"Cloudflare embeddings failed: {exc.response.status_code}"
            ) from exc
        except (httpx.TransportError, httpx.TimeoutException) as exc:
            raise EmbeddingError(f"Cloudflare unreachable: {type(exc).__name__}") from exc

        if response.status_code != 200:
            raise EmbeddingError(f"Cloudflare embeddings failed: {response.status_code}")
        payload = response.json()
        if not payload.get("success", True):
            raise EmbeddingError(f"Cloudflare embeddings failed: {payload.get('errors')}")
        vectors = _vectors_from(payload.get("result", payload))
        if len(vectors) != len(prompts):
            raise EmbeddingError(f"Asked for {len(prompts)} embeddings, got {len(vectors)}")
        for vector in vectors:
            if len(vector) != self._dimensions:
                raise EmbeddingError(
                    f"Expected {self._dimensions}-dim vectors, got {len(vector)}. "
                    "EMBEDDING_DIMENSIONS must match the database column."
                )
        return vectors

    async def embed_documents(self, documents: Sequence[DocumentText]) -> list[list[float]]:
        prompts = [document_prompt(d) for d in documents]
        vectors: list[list[float]] = []
        for start in range(0, len(prompts), self._batch_size):
            vectors.extend(await self._embed_batch(prompts[start : start + self._batch_size]))
        return vectors

    async def embed_query(self, question: str) -> list[float]:
        [vector] = await self._embed_batch([query_prompt(question)])
        return vector


def _daily_limit(response: httpx.Response) -> bool:
    """A 429 that means the day's free allowance is gone (not a per-minute limit)."""
    if response.status_code != 429:
        return False
    text = response.text.lower()
    return any(word in text for word in ("daily", "neuron", "allocation", "quota"))
