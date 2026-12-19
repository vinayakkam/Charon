"""Split source text into searchable chunks.

Sizes are in characters (roughly 4 per token): ~1,600 chars ≈ 400 tokens keeps a
chunk focused enough to match one question and small enough to quote as evidence.

Three strategies:
- prose (READMEs, docs, issues, PRs, transcripts): split on markdown headings, pack
  paragraphs, and start each chunk with its heading path so it reads on its own.
- code: pack whole lines, with a few lines of overlap, prefixed with the file path.
- message: one chunk unless it is long, then treated as prose.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

Strategy = Literal["prose", "code", "message"]

MAX_CHARS = 1600
OVERLAP_CHARS = 200
CODE_OVERLAP_LINES = 3

_HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")


@dataclass(frozen=True)
class ChunkConfig:
    max_chars: int = MAX_CHARS
    overlap_chars: int = OVERLAP_CHARS
    code_overlap_lines: int = CODE_OVERLAP_LINES


def _hard_split(text: str, size: int) -> list[str]:
    """Last resort for a single paragraph/line longer than a chunk: cut on spaces."""
    pieces: list[str] = []
    while len(text) > size:
        cut = text.rfind(" ", 0, size)
        cut = cut if cut > size // 2 else size
        pieces.append(text[:cut].strip())
        text = text[cut:].strip()
    if text:
        pieces.append(text)
    return pieces


def _sections(text: str) -> list[tuple[str, str]]:
    """(heading path, body) pairs. Headings nest: 'Setup > Database'."""
    path: list[tuple[int, str]] = []
    sections: list[tuple[str, str]] = []
    body: list[str] = []

    def flush() -> None:
        content = "\n".join(body).strip()
        if content:
            sections.append((" > ".join(title for _, title in path), content))
        body.clear()

    in_fence = False
    for line in text.splitlines():
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
        match = None if in_fence else _HEADING.match(line)
        if match:
            flush()
            level = len(match.group(1))
            path[:] = [(lvl, title) for lvl, title in path if lvl < level]
            path.append((level, match.group(2)))
        else:
            body.append(line)
    flush()
    return sections


def _pack(paragraphs: list[str], prefix: str, config: ChunkConfig) -> list[str]:
    budget = config.max_chars - len(prefix)
    chunks: list[str] = []
    current: list[str] = []
    size = 0

    for paragraph in paragraphs:
        pieces = _hard_split(paragraph, budget) if len(paragraph) > budget else [paragraph]
        for piece in pieces:
            if current and size + len(piece) + 2 > budget:
                chunks.append(prefix + "\n\n".join(current))
                # Carry the tail of the previous chunk so a fact split across the
                # boundary still appears whole in one chunk.
                tail = "\n\n".join(current)[-config.overlap_chars :]
                tail = tail[tail.find(" ") + 1 :] if " " in tail else tail
                current, size = ([tail], len(tail)) if config.overlap_chars else ([], 0)
            current.append(piece)
            size += len(piece) + 2

    if current:
        chunks.append(prefix + "\n\n".join(current))
    return chunks


def chunk_prose(text: str, config: ChunkConfig = ChunkConfig()) -> list[str]:
    chunks: list[str] = []
    for heading, body in _sections(text):
        prefix = f"{heading}\n" if heading else ""
        paragraphs = [p.strip() for p in re.split(r"\n\s*\n", body) if p.strip()]
        chunks.extend(_pack(paragraphs, prefix, config))
    return chunks


def chunk_code(
    text: str, path: str | None = None, config: ChunkConfig = ChunkConfig()
) -> list[str]:
    prefix = f"{path}\n" if path else ""
    budget = config.max_chars - len(prefix)
    lines: list[str] = []
    for line in text.splitlines():
        lines.extend(_hard_split(line, budget) if len(line) > budget else [line])

    chunks: list[str] = []
    start = 0
    while start < len(lines):
        end, size = start, 0
        while end < len(lines) and (size + len(lines[end]) + 1 <= budget or end == start):
            size += len(lines[end]) + 1
            end += 1
        body = "\n".join(lines[start:end]).strip("\n")
        if body.strip():
            chunks.append(prefix + body)
        if end >= len(lines):
            break
        start = max(start + 1, end - config.code_overlap_lines)
    return chunks


def chunk_text(
    text: str,
    strategy: Strategy,
    *,
    path: str | None = None,
    config: ChunkConfig = ChunkConfig(),
) -> list[str]:
    text = text.replace("\r\n", "\n").strip()
    if not text:
        return []
    if strategy == "code":
        return chunk_code(text, path, config)
    if strategy == "message" and len(text) <= config.max_chars:
        return [text]
    return chunk_prose(text, config)
