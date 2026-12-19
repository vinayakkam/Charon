"""Clean model output before it reaches Discord.

Every piece of LLM text Charon posts goes through `clean_answer` (CLAUDE.md, output
style). It removes filler, links the model made up, markdown headers, and enforces
the sentence/character caps. `banned_phrases` lets golden tests fail loudly if any
filler survives.
"""

from __future__ import annotations

import re
from collections.abc import Collection

# Openers that add nothing; removed from the start of the answer.
_OPENERS = [
    r"great question[.!,]?",
    r"good question[.!,]?",
    r"(?:certainly|sure|of course|absolutely|definitely)[.!,]?",
    r"(?:here(?:'s| is) (?:the|a|what)[^.:\n]*?[:.])",
    r"based on (?:the )?(?:provided |given |available )?(?:context|sources|information|"
    r"records|evidence|documents)[,:]?",
    r"according to (?:the )?(?:provided |given )?(?:context|sources|information|records)[,:]?",
    r"as an ai(?: language model)?[^.]*[.,]",
]
_OPENER_RE = re.compile(r"^\s*(?:" + "|".join(_OPENERS) + r")\s*", re.IGNORECASE)

# Sentences that are pure filler; dropped wherever they appear.
_FILLER_SENTENCE = re.compile(
    r"(?:I hope (?:this|that) helps|Let me know if|Feel free to|Hope this helps|"
    r"Is there anything else|Happy to help|I'd be happy to|In summary|To summari[sz]e|"
    r"Overall,|In conclusion)",
    re.IGNORECASE,
)

BANNED = (
    "great question",
    "i hope this helps",
    "hope this helps",
    "let me know if",
    "feel free to",
    "as an ai",
    "in summary",
    "in conclusion",
    "happy to help",
    "based on the provided context",
    "is there anything else",
)

_MD_LINK = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")
_BARE_URL = re.compile(r"(?<!\()https?://[^\s)>\]]+")
_HEADER = re.compile(r"^\s{0,3}#{1,6}\s+.*(?:\n|$)", re.MULTILINE)  # whole heading line
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9`\"'(\[*])")


def banned_phrases(text: str) -> list[str]:
    lowered = text.lower()
    return [phrase for phrase in BANNED if phrase in lowered]


def _normalize_url(url: str) -> str:
    return url.rstrip(".,;:!?").rstrip("/")


def strip_unknown_links(text: str, allowed_urls: Collection[str]) -> str:
    """Keep links that came from retrieved sources; drop the rest (keep link text)."""
    allowed = {_normalize_url(u) for u in allowed_urls}

    def md(match: re.Match[str]) -> str:
        label, url = match.group(1), match.group(2)
        return match.group(0) if _normalize_url(url) in allowed else label

    def bare(match: re.Match[str]) -> str:
        url = match.group(0)
        trailing = url[len(url.rstrip(".,;:!?")) :]
        return match.group(0) if _normalize_url(url) in allowed else trailing

    text = _MD_LINK.sub(md, text)
    return _BARE_URL.sub(bare, text)


def split_sentences(text: str) -> list[str]:
    return [s.strip() for s in _SENTENCE_END.split(text.strip()) if s.strip()]


def _cap(text: str, max_sentences: int, max_chars: int) -> str:
    sentences = split_sentences(text)[:max_sentences]
    kept: list[str] = []
    length = 0
    for sentence in sentences:
        extra = len(sentence) + (1 if kept else 0)
        if length + extra > max_chars:
            break
        kept.append(sentence)
        length += extra
    if kept:
        return " ".join(kept)
    # A single sentence longer than the cap: cut on a word and mark it.
    first = sentences[0] if sentences else text
    cut = first[: max_chars - 1].rsplit(" ", 1)[0].rstrip(" ,;:")
    return cut + "…"


def clean_answer(
    text: str,
    *,
    allowed_urls: Collection[str] = (),
    max_sentences: int = 3,
    max_chars: int = 600,
) -> str:
    text = _HEADER.sub("", text.strip())
    text = strip_unknown_links(text, allowed_urls)

    # Opener filler can stack ("Sure! Based on the context, ...").
    previous = None
    while previous != text:
        previous = text
        text = _OPENER_RE.sub("", text, count=1)

    sentences = [s for s in split_sentences(text) if not _FILLER_SENTENCE.search(s)]
    text = " ".join(sentences)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\s+([.,;:!?])", r"\1", text).strip()
    if text and text[0].islower():
        text = text[0].upper() + text[1:]
    if not text:
        return ""
    return _cap(text, max_sentences, max_chars)
