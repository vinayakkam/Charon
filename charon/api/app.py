"""HTTP side: health now; GitHub webhooks (Phase 7) and uploads (Phase 5) later."""

from __future__ import annotations

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncEngine

from charon import __version__
from charon.db.session import check_db


def create_app(engine: AsyncEngine) -> FastAPI:
    app = FastAPI(title="Charon", version=__version__, docs_url=None, redoc_url=None)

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

    return app
