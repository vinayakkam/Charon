"""Meetings: transcript → summary, decisions and action items.

The model returns structured JSON (validated); code then resolves owners to Discord
members and due phrases to dates. Nothing the transcript doesn't say is added: an
action without a stated owner or deadline keeps those empty.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path

from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import desc, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from charon.db.models import ActionItem, Meeting, Source
from charon.integrations.llm import ChatRequest, ChatUnavailableError, FallbackChat
from charon.integrations.transcribe import FallbackTranscriber, clean_text_transcript
from charon.services.clean import banned_phrases, clean_answer
from charon.services.dates import parse_due
from charon.services.indexer import Indexer, SourceDocument

log = logging.getLogger(__name__)

MAX_TRANSCRIPT_CHARS = 150_000  # ≈ 40k tokens: a long meeting, within every provider's context
MAX_SUMMARY = 5
MAX_DECISIONS = 10
MAX_ACTIONS = 25

EXTRACTION_SCHEMA: dict[str, object] = {
    "type": "object",
    "properties": {
        "summary": {"type": "array", "items": {"type": "string"}},
        "decisions": {"type": "array", "items": {"type": "string"}},
        "actions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "task": {"type": "string"},
                    "owner": {"type": "string"},
                    "due": {"type": "string"},
                    "quote": {"type": "string"},
                },
                "required": ["task", "owner", "due", "quote"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["summary", "decisions", "actions"],
    "additionalProperties": False,
}

EXTRACTION_PROMPT = """You turn a meeting transcript into a record for DevNation's Discord server.
Reply with JSON matching the schema. Use only what the transcript says.

summary: 3 to 5 bullets. Each is one concrete outcome, update or number, naming who or what.
  Never write generic lines like "the team discussed progress".
decisions: things the group agreed to do or not do, one sentence each. [] if none.
actions: tasks someone committed to or was given.
  task: short and imperative ("Wire the GitHub webhook").
  owner: the person's name exactly as said, or "" if nobody took it.
  due: the deadline words exactly as said ("next Friday", "20 Dec"), or "" if none was given.
  quote: the transcript line where it was assigned, word for word, at most 200 characters.
Never invent an owner, a date or a task."""


class ExtractedAction(BaseModel):
    task: str = Field(min_length=1)
    owner: str = ""
    due: str = ""
    quote: str = ""


class Extraction(BaseModel):
    summary: list[str]
    decisions: list[str]
    actions: list[ExtractedAction]


class ExtractionError(RuntimeError):
    pass


# --- owners ----------------------------------------------------------------------------


@dataclass(frozen=True)
class Member:
    id: int
    names: tuple[str, ...]  # display name, global name, username


def _norm(name: str) -> str:
    return re.sub(r"[^a-z0-9 ]", "", name.lower().lstrip("@")).strip()


@dataclass
class MemberDirectory:
    """Matches names said in a meeting to server members.

    Order: alias table (config), exact name, then unique first name. Ambiguous or
    unknown names stay unmatched rather than being pinned on the wrong person.
    """

    members: Sequence[Member] = ()
    aliases: dict[str, int] = field(default_factory=dict)

    def resolve(self, spoken: str) -> int | None:
        name = _norm(spoken)
        if not name or name.startswith("speaker"):
            return None
        for alias, member_id in self.aliases.items():
            if _norm(alias) == name:
                return member_id
        exact = {m.id for m in self.members if any(_norm(n) == name for n in m.names)}
        if len(exact) == 1:
            return exact.pop()
        first = name.split()[0]
        by_first = {
            m.id for m in self.members if any(_norm(n).split()[:1] == [first] for n in m.names if n)
        }
        return by_first.pop() if len(by_first) == 1 else None


# --- results ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ProcessedMeeting:
    meeting: Meeting
    actions: list[ActionItem]


def _clean_lines(lines: Iterable[str], limit: int) -> list[str]:
    seen: set[str] = set()
    cleaned: list[str] = []
    for line in lines:
        text = clean_answer(line.strip().lstrip("-•* "), max_sentences=2, max_chars=300)
        if not text or banned_phrases(text) or text.lower() in seen:
            continue
        seen.add(text.lower())
        cleaned.append(text)
        if len(cleaned) >= limit:
            break
    return cleaned


class MeetingService:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        *,
        chat: FallbackChat | None,
        transcriber: FallbackTranscriber | None,
        indexer: Indexer | None,
        upload_dir: Path,
    ) -> None:
        self._sessions = sessions
        self._chat = chat
        self._transcriber = transcriber
        self._indexer = indexer
        self.upload_dir = upload_dir

    def file_path(self, meeting_id: int, filename: str) -> Path:
        return self.upload_dir / f"{meeting_id}{Path(filename).suffix.lower()}"

    async def create(
        self,
        *,
        guild_id: int,
        title: str,
        held_on: date,
        uploaded_by: int,
        uploaded_by_name: str,
        channel_id: int | None,
        filename: str,
        kind: str,
        data: bytes,
    ) -> Meeting:
        async with self._sessions() as session, session.begin():
            meeting = Meeting(
                guild_id=guild_id, title=title, held_on=held_on, uploaded_by=uploaded_by,
                uploaded_by_name=uploaded_by_name, upload_channel_id=channel_id,
                source_filename=filename, source_kind=kind, status="queued",
            )  # fmt: skip
            session.add(meeting)
            await session.flush()
            path = self.file_path(meeting.id, filename)
            await asyncio.to_thread(path.parent.mkdir, parents=True, exist_ok=True)
            await asyncio.to_thread(path.write_bytes, data)
        return meeting

    async def _set(self, meeting_id: int, **values: object) -> None:
        async with self._sessions() as session, session.begin():
            await session.execute(update(Meeting).where(Meeting.id == meeting_id).values(**values))

    async def get(self, meeting_id: int) -> Meeting | None:
        async with self._sessions() as session:
            return await session.get(Meeting, meeting_id)

    # --- pipeline ----------------------------------------------------------------

    async def transcribe(self, meeting: Meeting) -> str:
        """Transcript text, from the stored transcript, a text upload, or audio."""
        if meeting.transcript:
            return meeting.transcript  # a retry after transcription already succeeded
        path = self.file_path(meeting.id, meeting.source_filename)
        if meeting.source_kind == "text":
            raw = (await asyncio.to_thread(path.read_bytes)).decode("utf-8", errors="replace")
            text, provider = clean_text_transcript(raw, meeting.source_filename), "upload"
        else:
            if self._transcriber is None:
                raise ExtractionError("No transcription provider is configured")
            await self._set(meeting.id, status="transcribing")
            result = await self._transcriber.transcribe(path)
            text, provider = result.text, result.provider
        if not text.strip():
            raise ExtractionError("The transcript is empty")
        await self._set(meeting.id, transcript=text, transcript_provider=provider)
        # Audio is deleted once its transcript is safely stored (no audio is kept).
        await asyncio.to_thread(path.unlink, missing_ok=True)
        return text

    async def extract(self, meeting: Meeting, transcript: str) -> tuple[Extraction, str]:
        if self._chat is None:
            raise ExtractionError("No chat provider is configured")
        request = ChatRequest(
            system=EXTRACTION_PROMPT,
            user=f"Meeting: {meeting.title}, held {meeting.held_on:%A %d %B %Y}\n\n"
            f"Transcript:\n{transcript[:MAX_TRANSCRIPT_CHARS]}",
            temperature=0.1,
            max_tokens=3000,
            json_schema=EXTRACTION_SCHEMA,
            schema_name="meeting_record",
        )
        last_error = ""
        for _ in range(2):  # one retry on malformed output; may land on another provider
            try:
                result = await self._chat.complete(request)
                return Extraction.model_validate(json.loads(result.text)), result.provider
            except (json.JSONDecodeError, ValidationError) as exc:
                last_error = f"invalid JSON from model: {exc}"[:300]
                log.warning("Meeting %s extraction: %s", meeting.id, last_error)
            except ChatUnavailableError as exc:
                last_error = str(exc)
                break
        raise ExtractionError(last_error or "extraction failed")

    async def process(self, meeting_id: int, members: MemberDirectory) -> ProcessedMeeting:
        meeting = await self.get(meeting_id)
        if meeting is None:
            raise ExtractionError(f"Meeting {meeting_id} no longer exists")
        transcript = await self.transcribe(meeting)

        await self._set(meeting_id, status="summarizing")
        try:
            extraction, provider = await self.extract(meeting, transcript)
        except ExtractionError as exc:
            # The transcript is saved and searchable; only the summary is missing.
            await self._set(meeting_id, status="needs_review", error=str(exc),
                            finished_at=datetime.now(UTC))  # fmt: skip
            refreshed = await self.get(meeting_id)
            assert refreshed is not None
            return ProcessedMeeting(refreshed, [])

        actions: list[ActionItem] = []
        for item in extraction.actions[:MAX_ACTIONS]:
            task = clean_answer(item.task, max_sentences=1, max_chars=200)
            if not task:
                continue
            owner_name = item.owner.strip() or None
            due_text = item.due.strip() or None
            actions.append(
                ActionItem(
                    meeting_id=meeting_id,
                    task=task,
                    owner_name=owner_name,
                    owner_discord_id=members.resolve(owner_name) if owner_name else None,
                    due_text=due_text[:100] if due_text else None,
                    due_on=parse_due(due_text, meeting.held_on),
                    quote=item.quote.strip()[:300] or None,
                )
            )

        async with self._sessions() as session, session.begin():
            session.add_all(actions)
            await session.execute(
                update(Meeting)
                .where(Meeting.id == meeting_id)
                .values(
                    status="done",
                    error=None,
                    summary=_clean_lines(extraction.summary, MAX_SUMMARY),
                    decisions=_clean_lines(extraction.decisions, MAX_DECISIONS),
                    summary_provider=provider,
                    finished_at=datetime.now(UTC),
                )
            )
        refreshed = await self.get(meeting_id)
        assert refreshed is not None
        return ProcessedMeeting(refreshed, actions)

    async def mark_failed(self, meeting_id: int, error: str) -> None:
        await self._set(meeting_id, status="failed", error=error[:2000],
                        finished_at=datetime.now(UTC))  # fmt: skip

    async def record_post(self, meeting_id: int, channel_id: int, message_id: int) -> None:
        await self._set(meeting_id, posted_channel_id=channel_id, posted_message_id=message_id)

    async def index_transcript(self, meeting: Meeting, url: str) -> None:
        """Make the transcript searchable in /ask, linked to its summary post."""
        if self._indexer is None or not meeting.transcript:
            return
        await self._indexer.index(
            [
                SourceDocument(
                    kind="meeting_transcript",
                    external_id=f"meeting:{meeting.id}",
                    url=url,
                    title=f"Meeting · {meeting.title} · {meeting.held_on:%d %b %Y}",
                    text=meeting.transcript,
                    created_at=datetime.combine(meeting.held_on, datetime.min.time(), UTC),
                    strategy="prose",
                )
            ]
        )

    async def index_missing_transcripts(self) -> int:
        """Re-index posted meetings whose transcript isn't searchable (e.g. after the
        embedding model changed). Returns how many were indexed."""
        if self._indexer is None:
            return 0
        async with self._sessions() as session:
            indexed = set(
                await session.scalars(
                    select(Source.external_id).where(Source.kind == "meeting_transcript")
                )
            )
            meetings = (
                await session.scalars(
                    select(Meeting).where(
                        Meeting.transcript.is_not(None), Meeting.posted_message_id.is_not(None)
                    )
                )
            ).all()
        missing = [m for m in meetings if f"meeting:{m.id}" not in indexed]
        for meeting in missing:
            url = (
                f"https://discord.com/channels/{meeting.guild_id}/"
                f"{meeting.posted_channel_id}/{meeting.posted_message_id}"
            )
            await self.index_transcript(meeting, url)
        return len(missing)

    # --- queries -----------------------------------------------------------------

    async def actions_for(self, meeting_id: int) -> list[ActionItem]:
        async with self._sessions() as session:
            rows = await session.scalars(
                select(ActionItem)
                .where(ActionItem.meeting_id == meeting_id)
                .order_by(ActionItem.id)
            )
            return list(rows)

    async def recent(self, guild_id: int, limit: int = 25) -> list[tuple[Meeting, int, int]]:
        """(meeting, open actions, all actions), newest first."""
        open_count = func.count(ActionItem.id).filter(ActionItem.status == "open")
        async with self._sessions() as session:
            rows = await session.execute(
                select(Meeting, open_count, func.count(ActionItem.id))
                .outerjoin(ActionItem, ActionItem.meeting_id == Meeting.id)
                .where(Meeting.guild_id == guild_id)
                .group_by(Meeting.id)
                .order_by(desc(Meeting.held_on), desc(Meeting.id))
                .limit(limit)
            )
            return [(m, int(o), int(a)) for m, o, a in rows]

    async def member_actions(
        self, owner_id: int, status: str = "open"
    ) -> list[tuple[ActionItem, Meeting]]:
        query = (
            select(ActionItem, Meeting)
            .join(Meeting, Meeting.id == ActionItem.meeting_id)
            .where(ActionItem.owner_discord_id == owner_id)
        )
        if status != "all":
            query = query.where(ActionItem.status == status)
        async with self._sessions() as session:
            rows = await session.execute(
                query.order_by(ActionItem.due_on.asc().nulls_last(), ActionItem.id)
            )
            return [(a, m) for a, m in rows]

    async def get_action(self, action_id: int) -> ActionItem | None:
        async with self._sessions() as session:
            return await session.get(ActionItem, action_id)

    async def complete_action(self, action_id: int, by: int) -> bool:
        """True if it was open and is now done."""
        async with self._sessions() as session, session.begin():
            done = await session.scalar(
                update(ActionItem)
                .where(ActionItem.id == action_id, ActionItem.status == "open")
                .values(status="done", done_at=datetime.now(UTC), done_by=by)
                .returning(ActionItem.id)
            )
        return done is not None
