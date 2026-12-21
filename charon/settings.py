"""Settings from `.env` (secrets, tuning) and `config/charon.toml` (server layout).

Everything is validated once at startup. A missing or malformed value stops the
process with a message that names the setting, instead of failing later inside a
command handler.
"""

from __future__ import annotations

import tomllib
from functools import lru_cache
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, Field, SecretStr, ValidationError, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_TOML = PROJECT_ROOT / "config" / "charon.toml"


PROVIDERS = ("gemini", "groq", "openrouter")


def _provider_list(value: str) -> list[str]:
    return [p.strip().lower() for p in value.split(",") if p.strip()]


class ChannelConfig(BaseModel):
    """Channel IDs from `config/charon.toml`. All optional until the phase that uses them."""

    output: int | None = None
    pr_feed: int | None = None
    decisions: int | None = None
    alerts: int | None = None
    digest: int | None = None
    indexed: list[int] = Field(default_factory=list)


class GitHubConfig(BaseModel):
    """Which repos and files to index, from `[github]` in config/charon.toml."""

    skip: list[str] = Field(default_factory=list)  # repo names never indexed
    include: list[str] = Field(default_factory=list)  # forks/archived repos to index anyway
    index_code: bool = True  # source files; docs and config are always indexed
    max_files_per_repo: int = Field(default=300, gt=0)
    max_file_kb: int = Field(default=100, gt=0)


class PrFeedConfig(BaseModel):
    """`[pr_feed]` in config/charon.toml."""

    enabled: bool = True
    repos: list[str] = Field(default_factory=list)  # empty: every synced repo
    events: list[str] = Field(
        default_factory=lambda: ["opened", "ready", "merged", "closed", "reopened", "review"]
    )
    poll_minutes: int = Field(default=5, ge=1)


class DigestConfig(BaseModel):
    """`[digest]` in config/charon.toml: when the weekly digest is posted (local time)."""

    enabled: bool = True
    weekday: Literal[
        "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"
    ] = "monday"
    hour: int = Field(default=10, ge=0, le=23)


class ServerConfig(BaseModel):
    channels: ChannelConfig = Field(default_factory=ChannelConfig)
    github: GitHubConfig = Field(default_factory=GitHubConfig)
    pr_feed: PrFeedConfig = Field(default_factory=PrFeedConfig)
    digest: DigestConfig = Field(default_factory=DigestConfig)
    aliases: dict[str, int] = Field(default_factory=dict)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Discord
    discord_token: SecretStr
    discord_guild_id: int

    # AI
    ai_provider: Literal["gemini"] = "gemini"
    gemini_api_key: SecretStr | None = None
    gemini_chat_model: str = "gemini-3.8-flash"
    # low | medium | high (3.8 Flash has no "minimal"). Empty = model default.
    gemini_thinking_level: str = "low"
    gemini_transcribe_model: str = "gemini-3.8-flash"
    gemini_embedding_model: str = "gemini-embedding-2"
    # Who turns text into search vectors. Changing it (or the model) needs a re-index:
    #   uv run python -m scripts.switch_embeddings
    embedding_provider: Literal["gemini", "cloudflare"] = "gemini"
    cloudflare_account_id: str | None = None
    cloudflare_api_token: SecretStr | None = None
    cloudflare_embedding_model: str = "@cf/google/embeddinggemma-2"
    embedding_dimensions: int = Field(default=768, gt=0)
    ai_temperature: float = Field(default=0.2, ge=0, le=2)
    ai_timeout_seconds: int = Field(default=30, gt=0)
    ai_max_retries: int = Field(default=5, ge=0)
    ai_requests_per_minute: int = Field(default=10, gt=0)
    embed_batch_size: int = Field(default=50, gt=0)

    # Which chat providers each kind of work uses, in order (comma-separated).
    # Gemini is kept for meetings so its quota goes to transcripts and summaries.
    chat_providers: str = "groq,openrouter"
    meeting_chat_providers: str = "gemini,groq,openrouter"

    # Fallback for chat (answers, summaries) and, later, transcription.
    # Not for embeddings: stored vectors only match the model that made them.
    groq_api_key: SecretStr | None = None
    groq_chat_model: str = "openai/gpt-oss-120b"
    groq_transcribe_model: str = "whisper-large-v3-turbo"
    # Last-resort chat fallback. Free models: about 50 requests/day in total.
    openrouter_api_key: SecretStr | None = None
    openrouter_chat_model: str = "openrouter/free"

    # /ask
    ask_max_sentences: int = Field(default=3, gt=0)
    ask_max_chars: int = Field(default=600, gt=0)
    ask_max_sources: int = Field(default=3, gt=0)
    ask_rate_limit_per_minute: int = Field(default=5, gt=0)
    ask_cache_minutes: int = Field(default=10, ge=0)
    # Cosine similarity a search hit needs to count as evidence (0-1). Raise it if
    # answers cite loosely related sources; lower it if real answers come back "not found".
    ask_min_similarity: float = Field(default=0.55, ge=0, le=1)

    # Database
    database_url: str = "postgresql+asyncpg://charon:charon@localhost:5432/charon"

    # GitHub
    github_org: str = "Ajiet-DevNation"
    github_app_id: str | None = None
    github_installation_id: str | None = None
    github_private_key_path: str | None = None
    github_token: SecretStr | None = None
    github_webhook_secret: SecretStr | None = None

    # Uploads
    upload_token: SecretStr | None = None
    upload_max_mb: int = Field(default=25, gt=0)
    upload_dir: Path = PROJECT_ROOT / "data" / "uploads"

    # App
    env: Literal["development", "production"] = "development"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    http_host: str = "0.0.0.0"  # noqa: S104 - container needs all interfaces
    http_port: int = Field(default=8000, gt=0, lt=65536)
    timezone: str = "Asia/Kolkata"

    server: ServerConfig = Field(default_factory=ServerConfig)

    @field_validator("database_url")
    @classmethod
    def _async_driver(cls, value: str) -> str:
        if not value.startswith("postgresql+asyncpg://"):
            raise ValueError("must start with postgresql+asyncpg://")
        return value

    @field_validator("timezone")
    @classmethod
    def _known_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except ZoneInfoNotFoundError as exc:
            raise ValueError(f"unknown timezone {value!r}") from exc
        return value

    @field_validator(
        "gemini_api_key",
        "groq_api_key",
        "openrouter_api_key",
        "cloudflare_api_token",
        "github_token",
        "github_webhook_secret",
        "upload_token",
        mode="before",
    )
    @classmethod
    def _blank_is_none(cls, value: object) -> object:
        # `.env` lines like `GEMINI_API_KEY=` mean "not set", not "empty secret".
        return None if value == "" else value

    @property
    def embedding_model_id(self) -> str:
        """Provider + model + size: vectors are only comparable when all three match."""
        model = (
            self.cloudflare_embedding_model
            if self.embedding_provider == "cloudflare"
            else self.gemini_embedding_model
        )
        return f"{self.embedding_provider}:{model}:{self.embedding_dimensions}"

    @property
    def chat_chain(self) -> list[str]:
        return _provider_list(self.chat_providers)

    @property
    def meeting_chat_chain(self) -> list[str]:
        return _provider_list(self.meeting_chat_providers)

    @field_validator("chat_providers", "meeting_chat_providers")
    @classmethod
    def _known_providers(cls, value: str) -> str:
        unknown = [p for p in _provider_list(value) if p not in PROVIDERS]
        if unknown:
            raise ValueError(
                f"unknown provider(s) {', '.join(unknown)}; use {', '.join(PROVIDERS)}"
            )
        return value

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    @property
    def is_production(self) -> bool:
        return self.env == "production"


class DatabaseSettings(BaseSettings):
    """Just the database URL, for Alembic and scripts that must not need a Discord token."""

    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env", env_file_encoding="utf-8", extra="ignore"
    )

    database_url: str = "postgresql+asyncpg://charon:charon@localhost:5432/charon"


class SettingsError(RuntimeError):
    """Raised with a readable list of problems when settings are invalid."""


def _load_server_config(path: Path) -> ServerConfig:
    if not path.exists():
        return ServerConfig()
    with path.open("rb") as handle:
        return ServerConfig.model_validate(tomllib.load(handle))


def load_settings(toml_path: Path = DEFAULT_TOML) -> Settings:
    try:
        server = _load_server_config(toml_path)
        return Settings(server=server)
    except ValidationError as exc:
        problems = []
        for error in exc.errors():
            name = ".".join(str(part) for part in error["loc"]).upper()
            problems.append(f"  - {name}: {error['msg']}")
        raise SettingsError(
            "Charon can't start: fix these settings in .env or config/charon.toml\n"
            + "\n".join(problems)
        ) from None
    except tomllib.TOMLDecodeError as exc:
        raise SettingsError(f"config/charon.toml is not valid TOML: {exc}") from None


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return load_settings()
