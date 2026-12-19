"""Meeting audio → text. Gemini first (labels speakers), Groq Whisper as fallback.

Text uploads (.txt .md .vtt .srt) skip transcription; subtitle timing lines are
stripped so only who-said-what remains.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import httpx
from google import genai
from google.genai import errors, types

log = logging.getLogger(__name__)

AUDIO_TYPES = {
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".mp4": "audio/mp4",
    ".wav": "audio/wav",
    ".ogg": "audio/ogg",
    ".oga": "audio/ogg",
    ".webm": "audio/webm",
    ".flac": "audio/flac",
}
TEXT_TYPES = {".txt", ".md", ".vtt", ".srt"}
GROQ_TRANSCRIBE_URL = "https://api.groq.com/openai/v1/audio/transcriptions"
GROQ_MAX_BYTES = 25 * 1024 * 1024  # free-tier upload limit

TRANSCRIBE_PROMPT = """Transcribe this meeting recording word for word, in its original language.
Label each turn with the speaker: use their name if someone says it or it is clear from
context, otherwise "Speaker 1", "Speaker 2" and so on, consistently.
Write one turn per line as `Name: what they said`.
No summary, no commentary, no timestamps, no headings."""

_TIMING = re.compile(
    r"^\s*(\d+\s*$|\d{1,2}:\d{2}(:\d{2})?[.,]\d{1,3}\s*-->\s*\d{1,2}:\d{2}(:\d{2})?[.,]\d{1,3}.*$)"
)
_VTT_SPEAKER = re.compile(r"<v\s+([^>]+)>")
_TAGS = re.compile(r"</?[^>]+>")


class TranscriptionError(RuntimeError):
    """This provider couldn't transcribe the file."""


def kind_of(filename: str) -> str | None:
    """'audio', 'text', or None if the file type isn't supported."""
    suffix = Path(filename).suffix.lower()
    if suffix in AUDIO_TYPES:
        return "audio"
    if suffix in TEXT_TYPES:
        return "text"
    return None


def clean_text_transcript(raw: str, filename: str) -> str:
    """Strip WEBVTT/SRT cue numbers and timings; keep speaker lines."""
    if Path(filename).suffix.lower() not in {".vtt", ".srt"}:
        return raw.replace("\r\n", "\n").strip()
    lines: list[str] = []
    for line in raw.replace("\r\n", "\n").split("\n"):
        stripped = line.strip()
        if not stripped or stripped == "WEBVTT" or stripped.startswith(("NOTE", "STYLE")):
            continue
        if _TIMING.match(stripped):
            continue
        speaker = _VTT_SPEAKER.search(stripped)
        text = _TAGS.sub("", stripped).strip()
        if speaker:
            text = f"{speaker.group(1).strip()}: {text}"
        if text and (not lines or lines[-1] != text):  # subtitles often repeat a cue
            lines.append(text)
    return "\n".join(lines)


@dataclass(frozen=True)
class Transcript:
    text: str
    provider: str


class Transcriber(Protocol):
    name: str

    async def transcribe(self, path: Path) -> str: ...


class GeminiTranscriber:
    name = "gemini"

    def __init__(self, *, api_key: str, model: str, timeout_seconds: int = 600) -> None:
        self._client = genai.Client(
            api_key=api_key, http_options=types.HttpOptions(timeout=timeout_seconds * 1000)
        )
        self._model = model

    async def transcribe(self, path: Path) -> str:
        mime = AUDIO_TYPES[path.suffix.lower()]
        try:
            uploaded = await self._client.aio.files.upload(
                file=str(path), config=types.UploadFileConfig(mime_type=mime)
            )
        except errors.APIError as exc:
            raise TranscriptionError(f"Gemini upload failed: {exc.code} {exc.status}") from exc
        try:
            # Uploaded audio is processed before it can be used.
            for _ in range(60):
                if uploaded.state != types.FileState.PROCESSING:
                    break
                await asyncio.sleep(2)
                uploaded = await self._client.aio.files.get(name=uploaded.name or "")
            if uploaded.state == types.FileState.FAILED or not uploaded.uri:
                raise TranscriptionError("Gemini couldn't process the audio file")

            response = await self._client.aio.models.generate_content(
                model=self._model,
                contents=types.Content(
                    role="user",
                    parts=[
                        types.Part.from_uri(file_uri=uploaded.uri, mime_type=mime),
                        types.Part.from_text(text=TRANSCRIBE_PROMPT),
                    ],
                ),
                config=types.GenerateContentConfig(temperature=0, max_output_tokens=30_000),
            )
        except errors.APIError as exc:
            raise TranscriptionError(f"Gemini {exc.code} {exc.status}") from exc
        finally:
            if uploaded.name:
                try:
                    await self._client.aio.files.delete(name=uploaded.name)
                except errors.APIError:
                    log.warning("Couldn't delete uploaded audio %s from Gemini", uploaded.name)
        text = (response.text or "").strip()
        if not text:
            raise TranscriptionError("Gemini returned an empty transcript")
        return text


class GroqWhisperTranscriber:
    name = "groq"

    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        timeout_seconds: int = 600,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._model = model
        self._http = httpx.AsyncClient(
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=timeout_seconds,
            transport=transport,
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def transcribe(self, path: Path) -> str:
        data = await asyncio.to_thread(path.read_bytes)
        if len(data) > GROQ_MAX_BYTES:
            raise TranscriptionError("File is over Groq's 25 MB limit")
        files = {"file": (path.name, data, AUDIO_TYPES[path.suffix.lower()])}
        form = {"model": self._model, "response_format": "text", "temperature": "0"}
        try:
            response = await self._http.post(GROQ_TRANSCRIBE_URL, data=form, files=files)
        except (httpx.TransportError, httpx.TimeoutException) as exc:
            raise TranscriptionError(f"Groq unreachable: {type(exc).__name__}") from exc
        if response.status_code != 200:
            raise TranscriptionError(f"Groq {response.status_code}")
        text = response.text.strip()
        if not text:
            raise TranscriptionError("Groq returned an empty transcript")
        return text


class FallbackTranscriber:
    def __init__(self, transcribers: Sequence[Transcriber]) -> None:
        if not transcribers:
            raise ValueError("FallbackTranscriber needs at least one transcriber")
        self.transcribers = list(transcribers)

    async def transcribe(self, path: Path) -> Transcript:
        reasons = []
        for transcriber in self.transcribers:
            try:
                return Transcript(await transcriber.transcribe(path), transcriber.name)
            except TranscriptionError as exc:
                reasons.append(f"{transcriber.name}: {exc}")
                log.warning("Transcription via %s failed (%s)", transcriber.name, exc)
        raise TranscriptionError("No transcriber could handle the file: " + "; ".join(reasons))
