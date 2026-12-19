"""Run /ask's pipeline on a question set and report how each behaves.

    uv run python -m scripts.eval_ask [path/to/questions.json]

Each entry: {"q": question, "expect": "answer" | "facts" | "not_found",
             "source_contains": optional text that must appear in a cited URL}.
Prints every answer, cited sources, and a pass count. Calls Gemini (and the
fallbacks) for real, so it spends quota: roughly two requests per prose question.
Edit tests/eval/ask_questions.json to match what's actually indexed.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

from charon.db.session import create_engine, create_sessionmaker
from charon.integrations.ratelimit import RequestPacer
from charon.services.ai import build_chat, close_chat
from charon.services.ask import AskService, NotFound, ProseAnswer, Unavailable
from charon.services.facts import FactAnswer, FactsService, NeedsRepo
from charon.services.search import build_search
from charon.settings import SettingsError, load_settings

DEFAULT = Path(__file__).resolve().parent.parent / "tests" / "eval" / "ask_questions.json"


async def main(path: Path) -> int:
    try:
        settings = load_settings()
    except SettingsError as exc:
        print(exc, file=sys.stderr)
        return 2
    engine = create_engine(settings.database_url)
    sessions = create_sessionmaker(engine)
    pacer = RequestPacer(settings.ai_requests_per_minute)
    search = build_search(settings, sessions, pacer=pacer)
    chat = build_chat(settings, pacer)
    service = AskService(
        retriever=search.retriever if search else None,
        chat=chat,
        facts=FactsService(sessions),
        min_similarity=settings.ask_min_similarity,
        cache_seconds=0,
    )

    cases = json.loads(await asyncio.to_thread(path.read_text, encoding="utf-8"))
    passed = 0
    for case in cases:
        outcome = await service.ask(case["q"])
        if isinstance(outcome, ProseAnswer):
            kind = "answer"
            urls = [s.url for s in outcome.sources]
            detail = f"{outcome.text}\n      sources: {urls} via {outcome.provider}"
            want = case.get("source_contains")
            ok = case["expect"] == "answer" and (
                not want or any(want.lower() in u.lower() for u in urls)
            )
        elif isinstance(outcome, FactAnswer):
            kind, detail = "facts", outcome.summary
            ok = case["expect"] == "facts"
        elif isinstance(outcome, NotFound | NeedsRepo):
            kind, detail = "not_found", "(not found)"
            ok = case["expect"] == "not_found"
        else:
            assert isinstance(outcome, Unavailable)
            kind, detail, ok = "unavailable", outcome.reason, False
        passed += ok
        print(f"{'PASS' if ok else 'FAIL'}  [{kind}] {case['q']}\n      {detail}")
    print(f"\n{passed}/{len(cases)} passed (min similarity {settings.ask_min_similarity})")
    await close_chat(chat)
    await engine.dispose()
    return 0 if passed == len(cases) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main(Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT)))
