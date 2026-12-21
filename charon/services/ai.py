"""Builds AI provider chains from settings.

Two chat chains, each an ordered list of providers that have a key:
- general (CHAT_PROVIDERS): /ask answers, repo overviews, decisions, digest highlights
- meetings (MEETING_CHAT_PROVIDERS): meeting summaries, decisions and action items
Meeting audio is transcribed by Gemini first, Groq Whisper as fallback.
"""

from __future__ import annotations

from collections.abc import Sequence

from charon.integrations.llm import (
    ChatProvider,
    FallbackChat,
    GeminiChat,
    GroqChat,
    OpenAICompatibleChat,
    OpenRouterChat,
)
from charon.integrations.ratelimit import RequestPacer
from charon.integrations.transcribe import (
    FallbackTranscriber,
    GeminiTranscriber,
    GroqWhisperTranscriber,
    Transcriber,
)
from charon.settings import Settings


def _provider(name: str, settings: Settings, pacer: RequestPacer) -> ChatProvider | None:
    timeout = settings.ai_timeout_seconds
    if name == "gemini" and settings.gemini_api_key is not None:
        return GeminiChat(
            api_key=settings.gemini_api_key.get_secret_value(),
            model=settings.gemini_chat_model,
            pacer=pacer,
            timeout_seconds=timeout,
            thinking_level=settings.gemini_thinking_level or None,
        )
    if name == "groq" and settings.groq_api_key is not None:
        return GroqChat(
            api_key=settings.groq_api_key.get_secret_value(),
            model=settings.groq_chat_model,
            timeout_seconds=timeout,
        )
    if name == "openrouter" and settings.openrouter_api_key is not None:
        return OpenRouterChat(
            api_key=settings.openrouter_api_key.get_secret_value(),
            model=settings.openrouter_chat_model,
            timeout_seconds=timeout,
        )
    return None


def build_chat(
    settings: Settings, pacer: RequestPacer, order: Sequence[str] | None = None
) -> FallbackChat | None:
    """Providers in `order` that have a key (default: the general chain). None if none do."""
    names = settings.chat_chain if order is None else order
    providers = [p for name in names if (p := _provider(name, settings, pacer)) is not None]
    return FallbackChat(providers) if providers else None


async def close_chat(chat: FallbackChat | None) -> None:
    if chat is None:
        return
    for provider in chat.providers:
        if isinstance(provider, OpenAICompatibleChat):
            await provider.aclose()


def build_transcriber(settings: Settings) -> FallbackTranscriber | None:
    """Gemini (speaker labels) first, Groq Whisper as fallback."""
    transcribers: list[Transcriber] = []
    if settings.gemini_api_key is not None:
        transcribers.append(
            GeminiTranscriber(
                api_key=settings.gemini_api_key.get_secret_value(),
                model=settings.gemini_transcribe_model,
            )
        )
    if settings.groq_api_key is not None:
        transcribers.append(
            GroqWhisperTranscriber(
                api_key=settings.groq_api_key.get_secret_value(),
                model=settings.groq_transcribe_model,
            )
        )
    return FallbackTranscriber(transcribers) if transcribers else None


async def close_transcriber(transcriber: FallbackTranscriber | None) -> None:
    if transcriber is None:
        return
    for item in transcriber.transcribers:
        if isinstance(item, GroqWhisperTranscriber):
            await item.aclose()
