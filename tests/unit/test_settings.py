from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from charon.settings import Settings, SettingsError, load_settings

BASE = {"discord_token": "x", "discord_guild_id": "123"}


def make(**overrides: str) -> Settings:
    return Settings(_env_file=None, **{**BASE, **overrides})  # type: ignore[arg-type]


def test_defaults() -> None:
    settings = make()
    assert settings.ai_provider == "gemini"
    assert settings.embedding_dimensions == 768
    assert settings.timezone == "Asia/Kolkata"
    assert settings.server.channels.indexed == []


def test_blank_secret_means_not_set() -> None:
    assert make(gemini_api_key="").gemini_api_key is None
    assert make(gemini_api_key="k").gemini_api_key is not None


def test_secrets_do_not_leak_in_repr() -> None:
    assert "supersecret" not in repr(make(discord_token="supersecret"))


def test_rejects_sync_database_driver() -> None:
    with pytest.raises(ValidationError, match="asyncpg"):
        make(database_url="postgresql://u:p@h/db")


def test_rejects_unknown_timezone() -> None:
    with pytest.raises(ValidationError, match="timezone"):
        make(timezone="Mars/Olympus")


def test_missing_token_names_the_setting(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DISCORD_TOKEN", raising=False)
    monkeypatch.setattr(Settings, "model_config", {**Settings.model_config, "env_file": None})
    with pytest.raises(SettingsError, match="DISCORD_TOKEN"):
        load_settings(tmp_path / "missing.toml")


def test_reads_channels_from_toml(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    toml = tmp_path / "charon.toml"
    toml.write_text("[channels]\noutput = 42\nindexed = [1, 2]\n", encoding="utf-8")
    monkeypatch.setenv("DISCORD_TOKEN", "x")
    monkeypatch.setenv("DISCORD_GUILD_ID", "1")
    settings = load_settings(toml)
    assert settings.server.channels.output == 42
    assert settings.server.channels.indexed == [1, 2]


def test_bad_toml_is_reported(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    toml = tmp_path / "charon.toml"
    toml.write_text("[channels\n", encoding="utf-8")
    with pytest.raises(SettingsError, match="not valid TOML"):
        load_settings(toml)


def test_chat_chain_follows_keys() -> None:
    from charon.integrations.ratelimit import RequestPacer
    from charon.services.ai import build_chat

    pacer = RequestPacer(10)
    assert build_chat(make(), pacer) is None
    only_groq = build_chat(make(groq_api_key="g"), pacer)
    assert only_groq is not None and [p.name for p in only_groq.providers] == ["groq"]
    keys = make(gemini_api_key="a", groq_api_key="g", openrouter_api_key="o")
    general = build_chat(keys, pacer)
    assert general is not None and [p.name for p in general.providers] == ["groq", "openrouter"]
    meetings = build_chat(keys, pacer, keys.meeting_chat_chain)
    assert meetings is not None
    assert [p.name for p in meetings.providers] == ["gemini", "groq", "openrouter"]


def test_provider_order_is_configurable_and_validated() -> None:
    settings = make(chat_providers="openrouter, Groq", meeting_chat_providers="gemini")
    assert settings.chat_chain == ["openrouter", "groq"]
    assert settings.meeting_chat_chain == ["gemini"]
    with pytest.raises(ValidationError, match="unknown provider"):
        make(chat_providers="groq,claude")
