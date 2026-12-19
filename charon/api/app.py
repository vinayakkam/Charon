"""HTTP side: health checks and GitHub webhooks."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncEngine

from charon import __version__
from charon.db.session import check_db

log = logging.getLogger(__name__)

PR_ACTIONS = {"opened", "reopened", "closed", "ready_for_review", "review_requested"}
MAX_WEBHOOK_BYTES = 10 * 1024 * 1024  # GitHub PR payloads are far smaller

EnqueuePr = Callable[[dict[str, Any]], Awaitable[None]]
FirstDelivery = Callable[[str], Awaitable[bool]]


def valid_signature(secret: str, body: bytes, header: str | None) -> bool:
    """GitHub signs the raw body with HMAC-SHA256: `sha256=<hex>`. Constant-time compare."""
    if not header or not header.startswith("sha256="):
        return False
    expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header.removeprefix("sha256="))


def create_app(
    engine: AsyncEngine,
    *,
    webhook_secret: str | None = None,
    enqueue_pr: EnqueuePr | None = None,
    first_delivery: FirstDelivery | None = None,
) -> FastAPI:
    app = FastAPI(
        title="Charon", version=__version__, docs_url=None, redoc_url=None, openapi_url=None
    )

    @app.get("/health")
    async def health() -> dict[str, str]:
        """Liveness: the process is up."""
        return {"status": "ok", "service": "charon", "version": __version__}

    @app.get("/ready")
    async def ready() -> JSONResponse:
        """Readiness: the database answers."""
        db = await check_db(engine)
        body = {"status": "ok" if db.ok else "unavailable", "db_revision": db.revision}
        return JSONResponse(body, status_code=200 if db.ok else 503)

    @app.post("/webhooks/github")
    async def github_webhook(request: Request) -> JSONResponse:
        if not webhook_secret or enqueue_pr is None:
            return JSONResponse({"error": "webhooks are not configured"}, status_code=404)
        declared = int(request.headers.get("content-length") or 0)
        if declared > MAX_WEBHOOK_BYTES:
            return JSONResponse({"error": "payload too large"}, status_code=413)
        body = await request.body()
        if len(body) > MAX_WEBHOOK_BYTES:
            return JSONResponse({"error": "payload too large"}, status_code=413)
        if not valid_signature(webhook_secret, body, request.headers.get("x-hub-signature-256")):
            log.warning("Rejected a GitHub webhook with a bad signature")
            return JSONResponse({"error": "bad signature"}, status_code=401)

        event = request.headers.get("x-github-event", "")
        if event == "ping":
            return JSONResponse({"status": "pong"})
        delivery = request.headers.get("x-github-delivery", "")
        if delivery and first_delivery is not None and not await first_delivery(delivery):
            return JSONResponse({"status": "duplicate"})  # GitHub redelivered; already handled

        try:
            payload = json.loads(body)
        except ValueError:
            return JSONResponse({"error": "body is not JSON"}, status_code=400)
        if event != "pull_request" or payload.get("action") not in PR_ACTIONS:
            return JSONResponse({"status": "ignored"})
        await enqueue_pr(
            {
                "repo": payload["repository"]["full_name"],
                "pr": payload["pull_request"],
                "action": payload["action"],
                "actor": (payload.get("sender") or {}).get("login"),
            }
        )
        return JSONResponse({"status": "queued"}, status_code=202)

    return app
