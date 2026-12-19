# CLAUDE.md — Charon (Python Discord bot)

Charon is DevNation's Discord bot. It answers questions from GitHub, Discord and meeting
transcripts; tracks decisions and action items; posts PR updates and a weekly digest.
**Read `PLAN.md` first** — it is the spec (commands, embed designs, phases, open decisions);
§11 has the current status. Operations (deploy, webhooks, backups, quotas): `docs/RUNBOOK.md`.
Card design rules live at the top of `charon/bot/embeds.py`; follow them for any new embed.

## Ground rules
- **New Python codebase.** Do not copy, port or import code from the old TypeScript repo
  (`Ajiet-DevNation/pluto`). Its lessons are summarised in `PLAN.md` §9; that is all we take.
- **Do not start a phase without being asked.** Work one phase at a time, in `PLAN.md` order.
- **Open decisions (`PLAN.md` §10) are not assumed.** If a task depends on one, ask.
- **Commits:** no `Co-Authored-By` trailers, no "Generated with" lines, no AI attribution of
  any kind in commits, PRs or code comments. Commit only when asked.

## Run
```bash
uv sync                          # install
docker compose up -d db          # local Postgres + pgvector
uv run alembic upgrade head      # migrate
uv run python main.py            # bot + API + scheduler
```
Checks (must pass before saying a task is done):
```bash
uv run ruff check . && uv run ruff format --check .
uv run mypy charon main.py
uv run pytest
```
Other:
```bash
UPDATE_GOLDEN=1 uv run pytest tests/unit/test_embeds.py   # accept an intended embed change
uv run python -m scripts.smoke_search                     # live Gemini search check (~3 requests)
```
- `gemini-embedding-2`: task goes in the text (`title: … | text: …` for documents,
  `task: question answering | query: …` for questions); every text is wrapped in its own
  `Content` or the API merges them into one vector.

## Architecture (keep it this way)
- `main.py` is the only entry point: settings → logging → DB check → bot + Uvicorn +
  scheduler on **one** asyncio loop via `asyncio.gather`; clean shutdown on Ctrl+C/SIGTERM
  (no `loop.add_signal_handler` on Windows).
- `charon/bot/cogs/*` — thin: parse options, call a service, pass a dataclass to `embeds.py`.
- `charon/bot/embeds.py` — **the only place embeds are built.** Uses the colour tokens and
  layouts in `PLAN.md` §4. Never build `discord.Embed` in a cog.
- `charon/services/*` — business logic, **no `discord` imports**, fully unit-testable.
- `charon/integrations/*` — external clients behind small interfaces (LLM, embeddings,
  transcription, GitHub). GitHub client is **GET-only**; anything else raises.
- `charon/db/*` — SQLAlchemy 2 async models; schema changes only via Alembic migrations.
- `charon/jobs/*` — scheduler + durable Postgres job queue. No in-memory timers for anything
  that must survive a restart.

## Non-negotiables
1. **Grounded or silent.** LLM is never called without retrieved evidence; links come only
   from retrieved sources; no evidence → the "Not in DevNation's records" embed.
2. **Counts/lists/states come from SQL**, never from the LLM.
3. **One embedding model for all sources**; dimension asserted at startup.
4. **Filters (repo, channel, opt-out, date) go inside the SQL query**, not after retrieval.
5. **Indexing is allowlist-only.** Never index Charon's output channel, private channels,
   bots, voice, or opted-out users. Opt-out is enforced at intake *and* in retrieval.
6. **Read-only** to GitHub and to other people's Discord messages.
7. **No pings:** `allowed_mentions=AllowedMentions.none()` on the bot; override only
   deliberately and narrowly.
8. **Secrets only from env.** Never log tokens, message bodies or transcripts at INFO.
9. Webhook HMAC and upload tokens compared with `hmac.compare_digest`; webhooks idempotent on
   `X-GitHub-Delivery`.

## Bot output style ("no AI slop")
- Short, factual, specific: names, numbers, dates, links. `/ask` ≤ 3 sentences / 600 chars.
- No greetings, sign-offs, "Great question", "I hope this helps", "In summary", hedging
  filler, restating the question, decorative emoji, or markdown headers inside answers.
- Masked links (`[PR #42 · pluto](url)`), Discord timestamps (`<t:unix:R>`), footer = context.
- Errors: ephemeral, red, one sentence what happened + one sentence what to do.
- All LLM text passes through `charon/services/clean.py`; golden tests fail on banned phrases.
- Respect Discord limits in the builder (title 256, description 4096, 25 fields, 6000 total);
  overflow → pagination, never silent truncation.

## Code style
- Python 3.12, full type hints, `mypy --strict` on `charon/`. `ruff` for lint + format.
- Async all the way (asyncpg, httpx.AsyncClient). No blocking calls on the event loop —
  CPU-heavy work (local transcription) goes to `asyncio.to_thread` or a job.
- Pydantic models for settings, LLM structured output and webhook payloads.
- Small modules, explicit names, no clever metaprogramming. Comments explain *why*.

## Testing
- Unit tests for every service; integration tests against Docker Postgres (`tests/integration`).
- No live LLM/GitHub/Discord calls in tests — use recorded fixtures in `tests/fixtures`.
- Every embed builder has a golden JSON snapshot test.
- Bug fix → regression test first.

## Config
- `.env` (secrets): `DISCORD_TOKEN`, `DATABASE_URL`, `GITHUB_APP_ID`, `GITHUB_PRIVATE_KEY_PATH`,
  `GITHUB_INSTALLATION_ID`, `GITHUB_WEBHOOK_SECRET`, `UPLOAD_TOKEN`, `GEMINI_API_KEY`.
- AI provider is **Gemini** (`google-genai`) for chat, structured output, transcription and
  embeddings (`gemini-embedding-2`, 768 dims). Keep it behind `charon/integrations/` interfaces.
  Handle 429s with backoff + resume; free-tier limits are tight during the first full index.
- `config/charon.toml` (non-secret): guild ID, channel IDs (output, PR feed, decisions,
  allowlist), GitHub org, digest schedule, timezone `Asia/Kolkata`, name→member aliases.
- Never commit `.env` or real `charon.toml`; keep the `.example` files current.
