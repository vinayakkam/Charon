"""Logging: readable lines locally, one JSON object per line in production.

Never pass tokens, message bodies or transcripts to a logger. Log IDs and counts.
"""

from __future__ import annotations

import json
import logging
import sys
from datetime import UTC, datetime

_NOISY = (
    "discord.gateway",
    "discord.http",
    "apscheduler.executors.default",
    "uvicorn.access",
    "httpx",  # one line per GitHub/Gemini request
    "google_genai",
)


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, object] = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


def configure_logging(level: str, *, json_output: bool) -> None:
    handler = logging.StreamHandler(sys.stdout)
    if json_output:
        handler.setFormatter(JsonFormatter())
    else:
        handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s", "%H:%M:%S")
        )

    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(level)

    for name in _NOISY:
        logging.getLogger(name).setLevel(max(logging.WARNING, root.level))
