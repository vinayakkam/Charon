"""Which Discord messages get indexed, and how they become searchable documents.

Pure functions over plain data (no discord.py objects), so the rules are easy to
test. The bot layer copies the fields it needs into `MessageData`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime

from charon.services.indexer import SourceDocument

MIN_CHARS = 15
_URL = re.compile(r"https?://\S+")


@dataclass(frozen=True)
class MessageData:
    message_id: int
    channel_id: int  # the indexed channel (a thread's parent, for thread messages)
    channel_name: str
    jump_url: str
    author_id: int
    author_name: str
    author_is_bot: bool
    is_system: bool
    content: str  # mentions already resolved to names
    created_at: datetime
    attachment_names: list[str] = field(default_factory=list)
    thread_name: str | None = None


def is_trivial(text: str) -> bool:
    """'ok', 'lol', '+1', a lone emoji: nothing a search could use. Links always count."""
    stripped = text.strip()
    return len(stripped) < MIN_CHARS and not _URL.search(stripped)


def skip_reason(message: MessageData, *, opted_out: bool) -> str | None:
    """None if the message should be indexed, else a short reason (for debug logs)."""
    if message.author_is_bot:
        return "bot author"
    if message.is_system:
        return "system message"
    if opted_out:
        return "author opted out"
    if is_trivial(message.content) and not message.attachment_names:
        return "too short"
    return None


def to_document(message: MessageData) -> SourceDocument:
    text = message.content.strip()
    if message.attachment_names:
        text = f"{text}\n[attachments: {', '.join(message.attachment_names)}]".strip()
    where = f"#{message.channel_name}"
    if message.thread_name:
        where += f" > {message.thread_name}"
    return SourceDocument(
        kind="discord_message",
        external_id=str(message.message_id),
        url=message.jump_url,
        text=text,
        title=f"{where} · {message.author_name}",
        author_id=str(message.author_id),
        author_name=message.author_name,
        channel_id=message.channel_id,
        created_at=message.created_at,
        strategy="message",
    )
