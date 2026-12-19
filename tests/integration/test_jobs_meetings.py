"""Job queue and the meeting pipeline against the real database (fake AI)."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import date
from pathlib import Path

import pytest
from sqlalchemy import delete, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from charon.db.models import ActionItem, Job, Meeting, Source
from charon.db.session import check_db, create_engine, create_sessionmaker
from charon.integrations.llm import ChatRequest, ChatResult, FallbackChat
from charon.jobs.queue import JobQueue, JobWorker, PermanentJobError
from charon.services.indexer import Indexer
from charon.services.meetings import MeetingService, Member, MemberDirectory
from charon.settings import DatabaseSettings
from tests.fakes import FakeEmbeddings

pytestmark = pytest.mark.integration
GUILD = 9_100_000_000
KIND = "test.kind"


@pytest.fixture
async def sessions() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_engine(DatabaseSettings().database_url)
    if not (await check_db(engine)).ok:
        await engine.dispose()
        pytest.skip("database not reachable")
    maker = create_sessionmaker(engine)

    async def cleanup() -> None:
        async with maker() as session, session.begin():
            await session.execute(delete(Job).where(Job.kind.like("test.%")))
            await session.execute(
                delete(Source).where(
                    Source.external_id.like("meeting:%"), Source.title.like("%Test sync%")
                )
            )
            await session.execute(delete(Meeting).where(Meeting.guild_id == GUILD))

    await cleanup()
    yield maker
    await cleanup()
    await engine.dispose()


# --- queue -------------------------------------------------------------------------


async def test_claim_complete(sessions: async_sessionmaker[AsyncSession]) -> None:
    queue = JobQueue(sessions)
    job_id = await queue.enqueue(KIND, {"x": 1})
    job = await queue.claim([KIND])
    assert job is not None and job.id == job_id and job.payload == {"x": 1} and job.attempts == 1
    assert await queue.claim([KIND]) is None  # running jobs aren't handed out twice
    await queue.complete(job_id)
    row = await queue.get(job_id)
    assert row is not None and row.status == "done"


async def test_failure_retries_then_gives_up(sessions: async_sessionmaker[AsyncSession]) -> None:
    queue = JobQueue(sessions)
    job_id = await queue.enqueue(KIND, {}, max_attempts=2)
    job = await queue.claim([KIND])
    assert job is not None
    assert await queue.fail(job, "boom")  # attempt 1 of 2: retried later
    async with sessions() as session, session.begin():
        await session.execute(update(Job).where(Job.id == job_id).values(run_at=text("now()")))
    job = await queue.claim([KIND])
    assert job is not None and job.attempts == 2
    assert not await queue.fail(job, "boom again")
    row = await queue.get(job_id)
    assert row is not None and row.status == "failed" and row.last_error == "boom again"


async def test_crashed_job_is_reclaimed_after_lock_expires(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    queue = JobQueue(sessions)
    job_id = await queue.enqueue(KIND, {})
    assert await queue.claim([KIND]) is not None
    async with sessions() as session, session.begin():
        await session.execute(
            update(Job)
            .where(Job.id == job_id)
            .values(locked_until=text("now() - interval '1 minute'"))
        )
    again = await queue.claim([KIND])
    assert again is not None and again.id == job_id and again.attempts == 2


async def test_worker_runs_handler_and_reports_final_failure(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    worker = JobWorker(JobQueue(sessions))
    seen: list[dict[str, object]] = []
    failures: list[str] = []

    async def ok(payload: dict[str, object]) -> None:
        seen.append(payload)

    async def bad(payload: dict[str, object]) -> None:
        raise PermanentJobError("file is gone")

    async def on_fail(payload: dict[str, object], error: str) -> None:
        failures.append(error)

    worker.register("test.ok", ok)
    worker.register("test.bad", bad, on_final_failure=on_fail)
    await worker.queue.enqueue("test.ok", {"n": 1})
    bad_id = await worker.queue.enqueue("test.bad", {})
    assert await worker.run_once() and await worker.run_once()
    assert not await worker.run_once()
    assert seen == [{"n": 1}]
    assert failures == ["PermanentJobError: file is gone"]  # permanent: no retry
    row = await worker.queue.get(bad_id)
    assert row is not None and row.status == "failed"


# --- meeting pipeline ------------------------------------------------------------------

TRANSCRIPT = """Khushi: Hybrid retrieval is merged.
Likhith: I'll wire the GitHub webhook by next Friday.
Khushi: Rahul, can you update the README sometime?
Khushi: Agreed, Neon is our production database."""

EXTRACTION = {
    "summary": ["Hybrid retrieval is merged.", "Great question!"],
    "decisions": ["Neon is the production database."],
    "actions": [
        {
            "task": "Wire the GitHub webhook",
            "owner": "Likhith",
            "due": "next Friday",
            "quote": "Likhith: I'll wire the GitHub webhook by next Friday.",
        },
        {"task": "Update the README", "owner": "Rahul", "due": "sometime", "quote": ""},
    ],
}


class ScriptedChat:
    def __init__(self, replies: list[str]) -> None:
        self.name, self.model, self.replies, self.calls = "gemini", "m", replies, 0

    @property
    def available(self) -> bool:
        return True

    async def complete(self, request: ChatRequest) -> ChatResult:
        assert request.json_schema is not None
        reply = self.replies[min(self.calls, len(self.replies) - 1)]
        self.calls += 1
        return ChatResult(reply, "gemini", "m")


async def make_meeting(service: MeetingService, tmp: Path) -> int:
    meeting = await service.create(
        guild_id=GUILD,
        title="Test sync",
        held_on=date(2026, 12, 16),
        uploaded_by=1,
        uploaded_by_name="Khushi",
        channel_id=5,
        filename="notes.txt",
        kind="text",
        data=TRANSCRIPT.encode(),
    )
    return meeting.id


def directory() -> MemberDirectory:
    return MemberDirectory([Member(42, ("Likhith R", "likhith"))])


async def test_text_meeting_end_to_end(
    sessions: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    chat = ScriptedChat([json.dumps(EXTRACTION)])
    service = MeetingService(
        sessions,
        chat=FallbackChat([chat]),
        transcriber=None,
        indexer=Indexer(sessions, FakeEmbeddings()),
        upload_dir=tmp_path,
    )
    meeting_id = await make_meeting(service, tmp_path)
    result = await service.process(meeting_id, directory())

    assert result.meeting.status == "done"
    assert result.meeting.summary == ["Hybrid retrieval is merged."]  # filler dropped
    assert result.meeting.decisions == ["Neon is the production database."]
    webhook, readme = result.actions
    assert webhook.owner_discord_id == 42 and webhook.due_on == date(2026, 12, 25)
    assert readme.owner_discord_id is None and readme.owner_name == "Rahul"
    assert readme.due_on is None and readme.due_text == "sometime"  # kept, not guessed
    assert not service.file_path(meeting_id, "notes.txt").exists()  # upload deleted

    first_action, _ = (await service.member_actions(42))[0]
    assert first_action.task == "Wire the GitHub webhook"
    assert await service.complete_action(webhook.id, by=42)
    assert not await service.complete_action(webhook.id, by=42)

    await service.index_transcript(result.meeting, "https://discord.com/channels/1/2/3")
    async with sessions() as session:
        source = await session.scalar(
            select(Source).where(Source.external_id == f"meeting:{meeting_id}")
        )
    assert source is not None and source.kind == "meeting_transcript"


async def test_malformed_json_retried_then_needs_review(
    sessions: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    chat = ScriptedChat(["not json", '{"summary": "wrong shape"}'])
    service = MeetingService(
        sessions, chat=FallbackChat([chat]), transcriber=None, indexer=None, upload_dir=tmp_path
    )
    meeting_id = await make_meeting(service, tmp_path)
    result = await service.process(meeting_id, directory())
    assert chat.calls == 2
    assert result.meeting.status == "needs_review"
    assert result.meeting.transcript and "Hybrid retrieval" in result.meeting.transcript
    async with sessions() as session:
        count = await session.scalar(
            select(ActionItem.id).where(ActionItem.meeting_id == meeting_id).limit(1)
        )
    assert count is None


async def test_recent_counts_open_actions(
    sessions: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    chat = ScriptedChat([json.dumps(EXTRACTION)])
    service = MeetingService(
        sessions, chat=FallbackChat([chat]), transcriber=None, indexer=None, upload_dir=tmp_path
    )
    meeting_id = await make_meeting(service, tmp_path)
    await service.process(meeting_id, directory())
    [(meeting, open_count, total)] = await service.recent(GUILD)
    assert (meeting.id, open_count, total) == (meeting_id, 2, 2)


async def test_final_failure_reaches_global_listener(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    worker = JobWorker(JobQueue(sessions))
    seen: list[tuple[str, str]] = []

    async def bad(payload: dict[str, object]) -> None:
        raise PermanentJobError("no file")

    async def listener(kind: str, error: str) -> None:
        seen.append((kind, error))

    worker.register("test.alert", bad)
    worker.on_any_final_failure = listener
    await worker.queue.enqueue("test.alert", {})
    assert await worker.run_once()
    assert seen == [("test.alert", "PermanentJobError: no file")]
