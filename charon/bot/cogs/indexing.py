"""Reads allowlisted channels into the search index.

- Live: new messages are queued and indexed in small batches (one Gemini request per
  batch instead of one per message). Edits re-index, deletes remove.
- Backfill: when a channel is added, its history (including public threads) is read
  oldest-first. A cursor makes this resumable, and on restart Charon catches up from
  the cursor, so messages posted while it was offline are not lost.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import TYPE_CHECKING

import discord
from discord.ext import commands

from charon.integrations.embeddings import EmbeddingError, EmbeddingQuotaExhaustedError
from charon.services.indexer import SourceDocument
from charon.services.messages import MessageData, skip_reason, to_document

if TYPE_CHECKING:
    from charon.bot.client import CharonBot
    from charon.settings import Settings

log = logging.getLogger(__name__)

FLUSH_SECONDS = 20
FLUSH_AT = 40  # flush early once this many messages are waiting
BACKFILL_BATCH = 100
MAX_PENDING = 5000
BACKFILL_RETRY_SECONDS = 600
BACKFILL_ATTEMPTS = 3

IndexableChannel = discord.TextChannel | discord.ForumChannel


def channel_problem(
    channel: discord.abc.GuildChannel, settings: Settings, me: discord.Member
) -> str | None:
    """Why a channel can't be indexed, or None if it can."""
    own = {settings.server.channels.output, settings.server.channels.alerts}
    if channel.id in own:
        return "Charon's own channels are never indexed, so it never cites itself."
    if not isinstance(channel, IndexableChannel):
        return "Only text, announcement and forum channels can be indexed."
    if not channel.permissions_for(channel.guild.default_role).view_channel:
        return "Private channels are never indexed. Only channels everyone can see."
    mine = channel.permissions_for(me)
    if not (mine.view_channel and mine.read_message_history):
        return "Charon can't read this channel. Give it View Channel and Read Message History."
    return None


def message_data(
    message: discord.Message, indexed_channel_id: int, channel_name: str, thread_name: str | None
) -> MessageData:
    return MessageData(
        message_id=message.id,
        channel_id=indexed_channel_id,
        channel_name=channel_name,
        jump_url=message.jump_url,
        author_id=message.author.id,
        author_name=message.author.display_name,
        author_is_bot=message.author.bot,
        is_system=message.is_system(),
        content=message.clean_content,
        created_at=message.created_at,
        attachment_names=[a.filename for a in message.attachments],
        thread_name=thread_name,
    )


class Indexing(commands.Cog):
    def __init__(self, bot: CharonBot) -> None:
        self.bot = bot
        self._pending: dict[str, tuple[SourceDocument, int]] = {}  # external_id → (doc, msg id)
        self._wake = asyncio.Event()
        self._flusher: asyncio.Task[None] | None = None
        self._backfills: dict[int, asyncio.Task[None]] = {}
        self._started = False
        self._last_deferral: str | None = None

    @property
    def enabled(self) -> bool:
        return self.bot.search is not None

    # --- lifecycle -------------------------------------------------------------

    async def cog_load(self) -> None:
        if self.enabled:
            self._flusher = asyncio.create_task(self._flush_loop(), name="index-flush")

    async def cog_unload(self) -> None:
        for task in self._backfills.values():
            task.cancel()
        if self._flusher:
            self._flusher.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._flusher
        await self.flush()

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        if self._started:  # on_ready fires again after reconnects
            return
        self._started = True
        if not self.enabled:
            log.warning("Channel indexing is off: GEMINI_API_KEY is not set")
            return
        await self._seed_from_config()
        for channel_id in self.bot.channels.ids:
            self.start_backfill(channel_id)

    async def _seed_from_config(self) -> None:
        guild = self.bot.get_guild(self.bot.settings.discord_guild_id)
        if guild is None:
            return
        for channel_id in self.bot.settings.server.channels.indexed:
            if self.bot.channels.is_indexed(channel_id):
                continue
            channel = guild.get_channel(channel_id)
            if channel is None:
                log.warning("Configured channel %s not found; skipped", channel_id)
                continue
            problem = channel_problem(channel, self.bot.settings, guild.me)
            if problem:
                log.warning("Configured channel #%s skipped: %s", channel.name, problem)
                continue
            await self.bot.channels.add(
                channel_id=channel.id, guild_id=guild.id, name=channel.name, added_by=None
            )
            log.info("Indexing #%s (from config/charon.toml)", channel.name)

    # --- which channel a message belongs to ---------------------------------------

    def resolve(self, channel: object) -> tuple[int, str, str | None] | None:
        """(indexed channel id, channel name, thread name) or None if not indexed."""
        if isinstance(channel, discord.Thread):
            if channel.is_private() or channel.parent_id is None:
                return None
            if not self.bot.channels.is_indexed(channel.parent_id):
                return None
            parent = channel.parent
            return channel.parent_id, parent.name if parent else "unknown", channel.name
        if isinstance(channel, IndexableChannel) and self.bot.channels.is_indexed(channel.id):
            return channel.id, channel.name, None
        return None

    def _document_for(self, message: discord.Message) -> SourceDocument | None:
        if message.guild is None or message.guild.id != self.bot.settings.discord_guild_id:
            return None
        where = self.resolve(message.channel)
        if where is None:
            return None
        data = message_data(message, *where)
        reason = skip_reason(data, opted_out=self.bot.privacy.is_opted_out(data.author_id))
        if reason:
            log.debug("Skipped message %s: %s", message.id, reason)
            return None
        return to_document(data)

    # --- live intake ------------------------------------------------------------

    def _enqueue(self, document: SourceDocument, message_id: int) -> None:
        if len(self._pending) >= MAX_PENDING:
            log.warning("Index queue full (%d); dropping message %s", MAX_PENDING, message_id)
            return
        self._pending[document.external_id] = (document, message_id)  # edits replace
        if len(self._pending) >= FLUSH_AT:
            self._wake.set()

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if not self.enabled:
            return
        document = self._document_for(message)
        if document:
            self._enqueue(document, message.id)

    @commands.Cog.listener()
    async def on_raw_message_edit(self, payload: discord.RawMessageUpdateEvent) -> None:
        if not self.enabled:
            return
        document = self._document_for(payload.message)
        if document:
            self._enqueue(document, payload.message.id)
        elif self.resolve(payload.message.channel):
            # Edited down to something we don't index (e.g. now trivial): drop it.
            await self._delete(payload.message_id)

    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent) -> None:
        if self.enabled:
            await self._delete(payload.message_id)

    @commands.Cog.listener()
    async def on_raw_bulk_message_delete(self, payload: discord.RawBulkMessageDeleteEvent) -> None:
        if self.enabled:
            for message_id in payload.message_ids:
                await self._delete(message_id)

    async def _delete(self, message_id: int) -> None:
        self._pending.pop(str(message_id), None)
        assert self.bot.search is not None
        await self.bot.search.indexer.delete("discord_message", str(message_id))

    async def _flush_loop(self) -> None:
        while True:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), timeout=FLUSH_SECONDS)
            self._wake.clear()
            try:
                await self.flush()
            except Exception:
                log.exception("Index flush failed; will retry")

    async def flush(self) -> None:
        if not self._pending or self.bot.search is None:
            return
        batch = dict(self._pending)
        try:
            result = await self.bot.search.indexer.index([doc for doc, _ in batch.values()])
        except EmbeddingError as exc:
            # Keep them queued for the next flush; log once per distinct reason, not
            # every 20 seconds while the quota is paused.
            if str(exc) != self._last_deferral:
                log.warning("Indexing %d messages deferred: %s", len(batch), exc)
                self._last_deferral = str(exc)
            return
        self._last_deferral = None
        for key, (_, message_id) in batch.items():
            if self._pending.get(key, (None, None))[1] == message_id:
                del self._pending[key]

        newest: dict[int, int] = {}
        for doc, message_id in batch.values():
            assert doc.channel_id is not None
            newest[doc.channel_id] = max(newest.get(doc.channel_id, 0), message_id)
        for channel_id, message_id in newest.items():
            await self.bot.channels.advance_cursor(channel_id, message_id)
        if result.added or result.updated:
            log.info("Indexed %d new, %d edited messages", result.added, result.updated)

    # --- backfill ---------------------------------------------------------------

    def start_backfill(self, channel_id: int) -> None:
        running = self._backfills.get(channel_id)
        if running and not running.done():
            return
        self._backfills[channel_id] = asyncio.create_task(
            self._backfill_with_retries(channel_id), name=f"backfill-{channel_id}"
        )

    def is_backfilling(self, channel_id: int) -> bool:
        task = self._backfills.get(channel_id)
        return task is not None and not task.done()

    async def _backfill_with_retries(self, channel_id: int) -> None:
        for attempt in range(1, BACKFILL_ATTEMPTS + 1):
            try:
                await self._backfill(channel_id)
                return
            except EmbeddingQuotaExhaustedError as exc:
                # Retrying before the reset can't work; the next start catches up.
                log.warning("Backfill of %s stopped: %s", channel_id, exc)
                return
            except EmbeddingError as exc:
                log.warning(
                    "Backfill of %s paused (%s); retry %d/%d in %d min",
                    channel_id,
                    exc,
                    attempt,
                    BACKFILL_ATTEMPTS,
                    BACKFILL_RETRY_SECONDS // 60,
                )
                await asyncio.sleep(BACKFILL_RETRY_SECONDS)
            except discord.Forbidden:
                log.warning("Backfill of %s stopped: missing Read Message History", channel_id)
                return
            except Exception:
                log.exception("Backfill of %s failed", channel_id)
                return

    async def _backfill(self, channel_id: int) -> None:
        assert self.bot.search is not None
        row = await self.bot.channels.get(channel_id)
        if row is None:
            return
        channel = self.bot.get_channel(channel_id)
        if not isinstance(channel, IndexableChannel):
            log.warning("Indexed channel %s is gone or unreadable; skipped", row.name)
            return

        # Capture the start point before anything advances the cursor.
        start = discord.Object(row.cursor_message_id) if row.cursor_message_id else None
        first_pass = not row.backfill_done
        totals = [0, 0]  # new, already indexed

        async def read(source: discord.abc.Messageable, thread: str | None) -> None:
            batch: list[tuple[SourceDocument, int]] = []
            # First pass reads everything (a live message may already have moved the
            # cursor past unread history); later passes read only what's new.
            after = None if first_pass else start
            async for message in source.history(limit=None, after=after, oldest_first=True):
                if message.guild is None:
                    continue
                data = message_data(message, channel.id, channel.name, thread)
                if skip_reason(data, opted_out=self.bot.privacy.is_opted_out(data.author_id)):
                    continue
                batch.append((to_document(data), message.id))
                if len(batch) >= BACKFILL_BATCH:
                    await self._index_backfill_batch(channel.id, batch, totals)
                    batch = []
            if batch:
                await self._index_backfill_batch(channel.id, batch, totals)

        if isinstance(channel, discord.TextChannel):
            await read(channel, None)
        for thread in await self._public_threads(channel):
            await read(thread, thread.name)

        if first_pass:
            await self.bot.channels.mark_backfill_done(channel.id)
        if totals[0] or first_pass:
            log.info("Backfill #%s: %d indexed, %d already up to date", channel.name, *totals)

    async def _index_backfill_batch(
        self, channel_id: int, batch: list[tuple[SourceDocument, int]], totals: list[int]
    ) -> None:
        assert self.bot.search is not None
        result = await self.bot.search.indexer.index([doc for doc, _ in batch])
        totals[0] += result.added + result.updated
        totals[1] += result.unchanged
        await self.bot.channels.advance_cursor(channel_id, max(mid for _, mid in batch))

    async def _public_threads(self, channel: IndexableChannel) -> list[discord.Thread]:
        threads = [t for t in channel.threads if not t.is_private()]
        try:
            async for thread in channel.archived_threads(limit=None):
                if not thread.is_private():
                    threads.append(thread)
        except discord.Forbidden:
            log.warning("Can't list archived threads in #%s", channel.name)
        return threads


async def setup(bot: CharonBot) -> None:
    await bot.add_cog(Indexing(bot))
