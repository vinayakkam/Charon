"""/meeting: upload a recording or transcript; get a summary and action items.

Processing runs as a durable job, so a restart mid-meeting resumes instead of
losing the upload. The summary is posted to the configured output channel (or the
channel the upload came from).
"""

from __future__ import annotations

import logging
from datetime import date, datetime
from typing import TYPE_CHECKING, Any, Literal

import discord
from discord import app_commands
from discord.ext import commands

from charon.bot import embeds
from charon.bot.views import Paginator
from charon.integrations.transcribe import TranscriptionError, kind_of
from charon.jobs.queue import PermanentJobError
from charon.services.decisions import JOB_KIND as DECISION_JOB
from charon.services.decisions import Candidate
from charon.services.meetings import MeetingService, Member, MemberDirectory

if TYPE_CHECKING:
    from charon.bot.client import CharonBot

log = logging.getLogger(__name__)
JOB_KIND = "meeting.process"
MB = 1024 * 1024


class Meetings(commands.GroupCog, group_name="meeting", group_description="Meeting notes"):
    def __init__(self, bot: CharonBot) -> None:
        self.bot = bot
        self.service = MeetingService(
            bot.sessions,
            chat=bot.meeting_chat or bot.chat,
            transcriber=bot.transcriber,
            indexer=bot.search.indexer if bot.search else None,
            upload_dir=bot.settings.upload_dir,
        )
        super().__init__()

    async def cog_load(self) -> None:
        self.bot.jobs.register(JOB_KIND, self._run_job, on_final_failure=self._job_failed)

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        try:
            indexed = await self.service.index_missing_transcripts()
        except Exception:
            log.exception("Re-indexing meeting transcripts failed; next start retries")
            return
        if indexed:
            log.info("Re-indexed %d meeting transcripts", indexed)

    # --- helpers ----------------------------------------------------------------

    def _today(self) -> date:
        return datetime.now(self.bot.settings.tz).date()

    def _post_channel_id(self, upload_channel_id: int | None) -> int | None:
        return self.bot.settings.server.channels.output or upload_channel_id

    def _directory(self, guild: discord.Guild | None) -> MemberDirectory:
        members = [
            Member(m.id, tuple(n for n in (m.display_name, m.global_name, m.name) if n))
            for m in (guild.members if guild else [])
            if not m.bot
        ]
        return MemberDirectory(members, dict(self.bot.settings.server.aliases))

    async def _send(self, channel_id: int | None, embed: discord.Embed) -> discord.Message | None:
        if channel_id is None:
            return None
        channel = self.bot.get_channel(channel_id) or await self.bot.fetch_channel(channel_id)
        if not isinstance(channel, discord.abc.Messageable):
            return None
        return await channel.send(embed=embed)

    # --- the job ----------------------------------------------------------------

    async def _run_job(self, payload: dict[str, Any]) -> None:
        await self.bot.wait_until_ready()
        meeting_id = int(payload["meeting_id"])
        meeting = await self.service.get(meeting_id)
        if meeting is None:
            raise PermanentJobError(f"meeting {meeting_id} was deleted")

        if meeting.status not in ("done", "needs_review"):
            guild = self.bot.get_guild(meeting.guild_id)
            try:
                result = await self.service.process(meeting_id, self._directory(guild))
            except FileNotFoundError as exc:
                raise PermanentJobError("the uploaded file is gone") from exc
            except TranscriptionError:
                raise  # transient: the queue retries with backoff
            meeting, actions = result.meeting, result.actions
        else:
            actions = await self.service.actions_for(meeting_id)  # a retry after processing

        if meeting.posted_message_id is None:  # never post the same summary twice
            embed = embeds.meeting_summary(
                meeting, actions, now=discord.utils.utcnow(), icon_url=self.bot.avatar_url
            )
            message = await self._send(self._post_channel_id(meeting.upload_channel_id), embed)
            if message is not None:
                await self.service.record_post(meeting_id, message.channel.id, message.id)
                await self.service.index_transcript(meeting, message.jump_url)
                await self._queue_decisions(meeting, message.jump_url)
        log.info("Meeting %s processed (%s, %d actions)", meeting_id, meeting.status, len(actions))

    async def _queue_decisions(self, meeting: Any, url: str) -> None:
        """Each decision from the meeting goes into the decision log, linked to the summary."""
        for index, statement in enumerate(meeting.decisions or []):
            candidate = Candidate(
                source_kind="meeting",
                source_ref=f"meeting:{meeting.id}:{index}",
                text=statement,
                url=url,
                decided_on=meeting.held_on,
                author_name=f"Meeting: {meeting.title}"[:100],
            )
            await self.bot.jobs.queue.enqueue(DECISION_JOB, candidate.payload())
        if meeting.decisions:
            self.bot.jobs.poke()

    async def _job_failed(self, payload: dict[str, Any], error: str) -> None:
        meeting_id = int(payload["meeting_id"])
        await self.service.mark_failed(meeting_id, error)
        meeting = await self.service.get(meeting_id)
        if meeting is not None:
            await self._send(
                meeting.upload_channel_id,
                embeds.meeting_failed(meeting, now=discord.utils.utcnow()),
            )

    # --- commands ---------------------------------------------------------------

    @app_commands.command(name="upload", description="Upload a meeting recording or transcript.")
    @app_commands.describe(
        file="Audio (mp3, m4a, wav, ogg, webm, flac) or transcript (txt, md, vtt, srt)",
        title="What the meeting was, e.g. Sprint sync",
        date="When it happened, YYYY-MM-DD (default: today)",
    )
    @app_commands.checks.cooldown(3, 600.0, key=lambda i: i.user.id)  # transcription is costly
    async def upload(
        self,
        interaction: discord.Interaction,
        file: discord.Attachment,
        title: app_commands.Range[str, 2, 120],
        date: str | None = None,
    ) -> None:
        now = discord.utils.utcnow()
        settings = self.bot.settings
        kind = kind_of(file.filename)
        problem = None
        if kind is None:
            problem = (
                "That file type isn't supported.",
                "Use mp3, m4a, wav, ogg, webm or flac audio, or a txt/md/vtt/srt transcript.",
            )
        elif file.size > settings.upload_max_mb * MB:
            problem = (
                f"The file is {file.size / MB:.0f} MB; the limit is {settings.upload_max_mb} MB.",
                "Compress it (mono, 64 kbps MP3 is plenty for speech) and try again.",
            )
        elif kind == "audio" and self.bot.transcriber is None:
            problem = (
                "Audio can't be transcribed: no AI key is set.",
                "Upload a text transcript instead, or add GEMINI_API_KEY.",
            )
        elif self.bot.chat is None:
            problem = (
                "Summaries are off: no chat provider key is set.",
                "Add GEMINI_API_KEY or GROQ_API_KEY to .env.",
            )

        held_on = self._today()
        if problem is None and date:
            try:
                held_on = datetime.strptime(date.strip(), "%Y-%m-%d").date()
            except ValueError:
                problem = (f'"{date}" isn\'t a date in YYYY-MM-DD form.', "Example: 2026-12-16.")
            else:
                if held_on > self._today():
                    problem = ("The meeting date is in the future.", "Use the day it happened.")
        if problem:
            await interaction.response.send_message(
                embed=embeds.error(*problem, now=now), ephemeral=True
            )
            return

        assert kind is not None and interaction.guild is not None
        await interaction.response.defer(ephemeral=True, thinking=True)
        meeting = await self.service.create(
            guild_id=interaction.guild.id,
            title=title.strip(),
            held_on=held_on,
            uploaded_by=interaction.user.id,
            uploaded_by_name=interaction.user.display_name,
            channel_id=interaction.channel_id,
            filename=file.filename,
            kind=kind,
            data=await file.read(),
        )
        await self.bot.jobs.queue.enqueue(JOB_KIND, {"meeting_id": meeting.id})
        self.bot.jobs.poke()
        await interaction.followup.send(
            embed=embeds.meeting_processing(
                meeting.id,
                meeting.title,
                audio=kind == "audio",
                post_channel_id=self._post_channel_id(interaction.channel_id),
                now=now,
            ),
            ephemeral=True,
        )

    @app_commands.command(name="summary", description="Show a meeting's summary and action items.")
    @app_commands.describe(meeting="The meeting")
    async def summary(self, interaction: discord.Interaction, meeting: int) -> None:
        now = discord.utils.utcnow()
        record = await self.service.get(meeting)
        if record is None or interaction.guild is None or record.guild_id != interaction.guild.id:
            await interaction.response.send_message(
                embed=embeds.error(
                    f"There's no meeting #{meeting}.",
                    "See all meetings with `/meeting list`.",
                    now=now,
                ),
                ephemeral=True,
            )
            return
        if record.status == "failed":
            embed = embeds.meeting_failed(record, now=now)
        elif record.status not in ("done", "needs_review"):
            embed = embeds.meeting_processing(
                record.id,
                record.title,
                audio=record.source_kind == "audio",
                post_channel_id=record.posted_channel_id,
                now=now,
            )
        else:
            actions = await self.service.actions_for(record.id)
            embed = embeds.meeting_summary(record, actions, now=now, icon_url=self.bot.avatar_url)
        await interaction.response.send_message(embed=embed)

    @app_commands.command(name="list", description="Recent meetings.")
    async def list_meetings(self, interaction: discord.Interaction) -> None:
        assert interaction.guild is not None
        rows = await self.service.recent(interaction.guild.id, limit=50)
        pages = embeds.meetings_pages(
            rows, now=discord.utils.utcnow(), icon_url=self.bot.avatar_url
        )
        await self._send_pages(interaction, pages)

    @app_commands.command(name="actions", description="Action items for you or another member.")
    @app_commands.describe(owner="Whose items (default: you)", status="Open, done or all")
    async def actions(
        self,
        interaction: discord.Interaction,
        owner: discord.Member | None = None,
        status: Literal["open", "done", "all"] = "open",
    ) -> None:
        member = owner or interaction.user
        items = await self.service.member_actions(member.id, status)
        pages = embeds.actions_pages(
            member.display_name,
            items,
            today=self._today(),
            status=status,
            now=discord.utils.utcnow(),
            icon_url=self.bot.avatar_url,
        )
        await self._send_pages(interaction, pages)

    @app_commands.command(name="done", description="Mark one of your action items as done.")
    @app_commands.describe(action="The action item")
    async def done(self, interaction: discord.Interaction, action: int) -> None:
        now = discord.utils.utcnow()
        item = await self.service.get_action(action)
        if item is None:
            await interaction.response.send_message(
                embed=embeds.error(
                    f"There's no action item #{action}.",
                    "See yours with `/meeting actions`.",
                    now=now,
                ),
                ephemeral=True,
            )
            return
        is_admin = interaction.permissions.manage_guild
        if item.owner_discord_id != interaction.user.id and not is_admin:
            await interaction.response.send_message(
                embed=embeds.error(
                    "Only the owner or a server admin can close this item.",
                    "Ask them to run `/meeting done`.",
                    now=now,
                ),
                ephemeral=True,
            )
            return
        if not await self.service.complete_action(action, interaction.user.id):
            embed = embeds.success("Already done", f"`#{action}` was already marked done.", now=now)
        else:
            embed = embeds.success("Action item done", f"`#{action}` {item.task}", now=now)
        await interaction.response.send_message(embed=embed, ephemeral=True)

    async def _send_pages(
        self, interaction: discord.Interaction, pages: list[discord.Embed]
    ) -> None:
        if len(pages) == 1:
            await interaction.response.send_message(embed=pages[0])
            return
        view = Paginator(pages, interaction.user.id)
        await interaction.response.send_message(embed=pages[0], view=view)
        view.message = await interaction.original_response()

    # --- autocomplete -----------------------------------------------------------

    @summary.autocomplete("meeting")
    async def meeting_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[int]]:
        if interaction.guild is None:
            return []
        rows = await self.service.recent(interaction.guild.id, limit=50)
        needle = current.lower()
        return [
            app_commands.Choice(name=f"#{m.id} {m.title} ({m.held_on:%d %b})"[:100], value=m.id)
            for m, _, _ in rows
            if needle in m.title.lower() or needle in str(m.id)
        ][:25]

    @done.autocomplete("action")
    async def action_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[int]]:
        items = await self.service.member_actions(interaction.user.id, "open")
        needle = current.lower()
        return [
            app_commands.Choice(name=f"#{a.id} {a.task}"[:100], value=a.id)
            for a, _ in items
            if needle in a.task.lower() or needle in str(a.id)
        ][:25]


async def setup(bot: CharonBot) -> None:
    await bot.add_cog(Meetings(bot))
