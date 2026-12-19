"""Builds the chat chain from settings: Gemini, then Groq, then OpenRouter, for each
provider whose key is set."""

from __future__ import annotations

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


def build_chat(settings: Settings, pacer: RequestPacer) -> FallbackChat | None:
    """None when no chat provider has a key."""
    providers: list[ChatProvider] = []
    if settings.gemini_api_key is not None:
        providers.append(
            GeminiChat(
                api_key=settings.gemini_api_key.get_secret_value(),
                model=settings.gemini_chat_model,
                pacer=pacer,
                timeout_seconds=settings.ai_timeout_seconds,
                thinking_level=settings.gemini_thinking_level or None,
            )
        )
    if settings.groq_api_key is not None:
        providers.append(
            GroqChat(
                api_key=settings.groq_api_key.get_secret_value(),
                model=settings.groq_chat_model,
                timeout_seconds=settings.ai_timeout_seconds,
            )
        )
    if settings.openrouter_api_key is not None:
        providers.append(
            OpenRouterChat(
                api_key=settings.openrouter_api_key.get_secret_value(),
                model=settings.openrouter_chat_model,
                timeout_seconds=settings.ai_timeout_seconds,
            )
        )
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
