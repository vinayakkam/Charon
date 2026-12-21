"""Health snapshot for `/admin status`. Pure data; no Discord imports."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta


@dataclass(frozen=True)
class StatusReport:
    version: str
    environment: str
    uptime: timedelta
    gateway_latency_ms: float | None
    guild_name: str
    command_count: int
    db_ok: bool
    db_latency_ms: float | None
    db_revision: str | None
    db_expected_revision: str | None
    db_error: str | None
    scheduler_running: bool
    scheduled_jobs: int
    ai_provider: str
    ai_key_configured: bool
    ai_chat_model: str
    ai_embedding_model: str
    ai_paused_until: datetime | None = None
    ai_chat_chain: str = "off"  # e.g. "Gemini → Groq"
    ai_fallbacks: int = 0
    ai_meeting_chain: str = "off"
    index_sources: int = 0
    index_chunks: int = 0
    github_auth: str = "off"  # token | anonymous | off
    github_repos: int = 0
    github_running: bool = False
    github_last_sync: datetime | None = None
    github_last_summary: str | None = None
    github_rate_remaining: int | None = None
    github_rate_limit: int | None = None

    @property
    def db_current(self) -> bool:
        return self.db_ok and self.db_revision == self.db_expected_revision

    @property
    def healthy(self) -> bool:
        return self.db_current and self.scheduler_running


def format_duration(delta: timedelta) -> str:
    """`3d 4h`, `4h 12m`, `12m 5s`, `5s`: two most significant units, no filler."""
    total = max(0, int(delta.total_seconds()))
    days, rem = divmod(total, 86_400)
    hours, rem = divmod(rem, 3_600)
    minutes, seconds = divmod(rem, 60)
    parts = [(days, "d"), (hours, "h"), (minutes, "m"), (seconds, "s")]
    shown = [f"{value}{unit}" for value, unit in parts if value][:2]
    return " ".join(shown) or "0s"
