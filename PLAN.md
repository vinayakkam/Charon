# Charon: Plan of Action (Python)

Charon is a Discord bot for DevNation. It answers questions from the Ajiet-DevNation GitHub
repos, selected Discord channels and meeting transcripts. It also tracks decisions and
action items, and posts PR updates and a weekly digest.

This is a **new Python build**, started with `python main.py`. The old TypeScript repo
(`Ajiet-DevNation/pluto`) is not reused. It was read only for lessons (§9).

---

## 1. Product rules

1. **Grounded or silent.** Every answer, decision, digest line and summary links to a source. If there's no source, Charon says so in one line.
2. **No filler.** Bot text is short, specific and factual. No greetings, no "Great question", no "I hope this helps", no emoji spam, no restating the question, no vague summaries ("the team discussed various topics"). Names, numbers, dates, links.
3. **Read-only.** Charon never writes to GitHub and never edits or deletes anyone's Discord messages. It only posts its own messages.
4. **Privacy first.** Index allowlisted channels only. Never index Charon's own channel, private channels or voice. `/optout` purges existing data and blocks future intake.
5. **Never pings.** `allowed_mentions` is none globally. Owners appear as mentions that render but don't notify, except when the user asks for their own actions.
6. **Embeds everywhere.** Every user-facing reply is a designed embed (§4), never a raw text dump.

---

## 2. Commands (final surface)

| Command | Options | Who | Reply |
|---------|---------|-----|-------|
| `/ask` | `question` (req) · `repo` (autocomplete) · `source` (github/discord/meetings) | everyone | public |
| `/decisions` | `topic` (req) · `since` (YYYY-MM-DD) | everyone | public, paginated |
| `/digest` | `days` (1–30, default 7) | everyone | public |
| `/meeting upload` | `file` (attachment, req) · `title` (req) · `date` (default today) | everyone | ephemeral "processing", then public summary |
| `/meeting summary` | `meeting` (autocomplete) | everyone | public |
| `/meeting list` | `limit` (default 10) | everyone | public, paginated |
| `/meeting actions` | `owner` (member, default you) · `status` (open/done/all) | everyone | public, paginated |
| `/meeting done` | `action_id` (autocomplete: your open items) | owner or Manage Server | ephemeral |
| `/optout` / `/optin` | none | everyone | ephemeral with confirm buttons |
| `/help` | none | everyone | ephemeral |
| `/admin channels add / remove / list` | `channel` | Manage Server | ephemeral |
| `/admin reindex` | `target` (github/discord/all) | Manage Server | ephemeral |
| `/admin status` | none | Manage Server | ephemeral: index counts, last sync, job queue, provider health |

**Automatic (no command):**
- **PR feed:** GitHub webhook events go to the configured `#pr-feed` channel (§4.5).
- **Weekly digest:** posted every Monday at 10:00 IST to `#charon` (configurable).
- **Live indexing:** messages in allowlisted channels, including edits and deletes.

Commands are synced to the guild (not globally) on startup, so changes appear instantly.

---

## 3. Feature specs (refined)

### F1 GitHub indexing
- Public, non-archived repos in `Ajiet-DevNation`. Forks are skipped unless allowlisted.
- Indexes README and `docs/**`, issues with comments, PRs (body, state, merged_at, files changed), commit messages, and allowlisted source/config files (≤ 200 KB; no lockfiles, `node_modules`, `dist` or binaries).
- Counts and states are kept in tables (`repos`, `prs`, `issues`, `commits`), so "how many open PRs in X" is answered by SQL, not an LLM.
- Sync: incremental every 30 min (`since` + ETag), full sweep nightly, and instantly on webhook events. Content that hasn't changed (by hash) is never re-embedded.

### F2 Discord indexing
- Only channels in the allowlist (seeded from config, editable via `/admin channels`).
- Live: `on_message`, `on_raw_message_edit` (re-index), `on_raw_message_delete` (remove).
- Backfill per channel with a saved cursor; resumable and rate-limit aware.
- Skips bots, system messages, opted-out users and Charon's own channel. Short messages (< 15 chars with no link) are grouped into conversation windows rather than indexed one by one.

### F3 Meeting uploads
- Accepted: `.txt .md .vtt .srt` transcripts and `.mp3 .m4a .wav .ogg .webm` audio (size limit = D3).
- Audio is transcribed by Gemini (with speaker labels, returned as JSON), then the audio is deleted. Only the transcript is stored.
- Runs as a durable job. The uploader sees a progress embed; the final summary goes to `#charon`.

### F4 `/ask`
- Routes the question: **facts** (counts, lists, latest PR, who opened #N) use SQL; **prose** uses retrieval and the LLM.
- Retrieval: hybrid vector + full-text search, with filters inside SQL, merged with RRF and top-k = 8.
- Evidence gate: below the threshold, the reply is the "not found" embed. The LLM is never called without evidence.
- Answer: ≤ 3 sentences / ≤ 600 chars, plain statements, only from the given chunks.
- Sources: 1–3 links, taken from the retrieved chunks only. Any URL the model writes itself is stripped.
- Limits: 5 asks per user per minute; identical questions are cached for 10 min.

### F5 `/decisions`
- A decision is `{topic, statement, decided_on, status, source}`.
- Sources:
  - every human message in `#decisions`;
  - decisions extracted from meeting transcripts;
  - PRs or issues labelled `decision`.
- Search: hybrid over decisions, newest first. If a newer decision on the same topic exists, the older one is marked **Superseded** and links to the newer one.

### F6 `/digest`
- Window: last N days (command) or Monday–Sunday (weekly post). The weekly post is stored and never posted twice.
- **Deterministic sections** (counts and links): Shipped (merged PRs), Opened PRs, New issues, Decisions, Meetings, Active threads (top 3 by replies in indexed channels).
- **Highlights:** at most 3 bullets written by the LLM *only* from the items above, each ending in a link. Skipped entirely in a quiet week (no "it was a quiet week" text, just the empty-state embed).

### F7 PR notifications
- `POST /webhooks/github`: HMAC `X-Hub-Signature-256` check (constant-time); idempotent on `X-GitHub-Delivery`.
- Events: opened, ready_for_review, review_requested, merged, closed (unmerged), reopened. Drafts are ignored until ready. Per-repo and per-event filters live in config.
- The first event for a PR creates a post. Later events for the same PR are posted as **replies to that post**, so one PR reads as one conversation.
- If no public URL is available yet: poll every 5 min (same formatter).

### F8 Meeting summaries + action items
- LLM extraction with a strict JSON schema (validated by pydantic; one retry, then the meeting is marked `needs_review`):
  - `summary`: 3–5 bullets, each a concrete outcome;
  - `decisions[]`;
  - `actions[]`, each `{task, owner, due, quote}`.
- Owner resolution: transcript name → guild member (nickname, display name, alias table in config). If unresolved, the raw name is kept and the item is flagged.
- Due dates: relative phrases ("next Friday") are resolved against the meeting date in `Asia/Kolkata`. If no date is stated, `due = none`; nothing is invented.
- Each action keeps the source `quote`, so owners can see why it was assigned.

### F9 `/optout`
- Confirm button → mark the user, delete their indexed chunks, and skip them in intake *and* in retrieval SQL.
- `/optin` resumes indexing of future messages only.

---

## 4. Embed design system

All embeds are built by one module, `charon/bot/embeds.py`. Cogs never build embeds inline.

### 4.1 Tokens

| Token | Hex | Use |
|-------|-----|-----|
| `BRAND` | `#7C6CF2` | answers, help, general |
| `SUCCESS` | `#2EA043` | confirmations, completed |
| `WARN` | `#D29922` | not found, partial, needs review |
| `ERROR` | `#CF222E` | errors |
| `PR_OPEN` | `#2DA44E` | PR opened / reopened / ready |
| `PR_MERGED` | `#8250DF` | PR merged |
| `PR_CLOSED` | `#CF222E` | PR closed unmerged |
| `PR_REVIEW` | `#BF8700` | review requested |
| `MEETING` | `#0969DA` | meeting summaries / actions |
| `DIGEST` | `#1F6FEB` | digest |

### 4.2 Rules
- **Author line** = feature label ("Charon · Answer", "Charon · Decisions"), with the bot avatar as icon.
- **Title** = the subject (question, topic, PR title), max 256 chars, truncated with "…".
- Links are always masked: `[PR #42 · pluto](url)`, never bare URLs.
- Times are Discord timestamps: `<t:unix:R>` for recency, `<t:unix:D>` for dates. They render in each reader's own timezone.
- **Footer** = context ("3 sources · asked by Khushi" / "Week 51 · 9–15 Dec"), plus the embed timestamp.
- Limits are enforced by the builder: description ≤ 4096, fields ≤ 25, total ≤ 6000. Overflow moves to pagination, never silent truncation.
- At most one status glyph per line (`●` state dot or `✓`). No decorative emoji.
- Pagination: `discord.ui.View` with ◀ ▶ buttons and a page counter, 5 items per page, a 5 min timeout, and only the invoker can page.
- Errors: one sentence on what went wrong plus one sentence on what to do. Always ephemeral.

### 4.3 `/ask`
```
Charon · Answer                                   [BRAND]
How does the meeting reminder get scheduled?
────────────────────────────────────────────────────────
Reminders are stored in the jobs table with run_at set one
hour before start and picked up by the scheduler loop.
Missed jobs run on restart.

Sources
1. [PR #57 · pluto: durable reminders](…)
2. [#decisions · 14 Nov](…)
────────────────────────────────────────────────────────
2 sources · asked by Likhith                    today 18:02
```
**Not found** (`WARN`): title "Not in DevNation's records". Body: "Nothing indexed matches this question." The field "Try" lists specific next steps (`repo:` filter, `/decisions`, rephrase with a repo name).

### 4.4 `/decisions`
```
Charon · Decisions                                [BRAND]
Topic: database
────────────────────────────────────────────────────────
● 14 Nov 2026 · Active
  Use Neon Postgres with pgvector for all search data.
  [#decisions](…)

● 02 Nov 2026 · Superseded by 14 Nov
  Use SQLite for local storage.
  [Meeting · Sprint sync](…)
────────────────────────────────────────────────────────
Page 1/2 · 7 decisions                     ◀  ▶
```

### 4.5 PR notification
```
[avatar] khushi-dn                               [PR_MERGED]
Merged · #42 Add hybrid retrieval
────────────────────────────────────────────────────────
Repo        pluto
Branch      feat/retrieval → main
Changes     +412 −88 · 9 files
Reviewers   Likhith, Pragathi
────────────────────────────────────────────────────────
Ajiet-DevNation/pluto                        <timestamp>
```
The title links to the PR. The PR body is not dumped in: at most its first 200 characters, cleaned of markdown and checkboxes.

### 4.6 Meeting summary
```
Charon · Meeting                                   [MEETING]
Sprint sync, 16 Dec 2026
────────────────────────────────────────────────────────
• Retrieval moves to hybrid search this sprint
• Website launch slips to 22 Dec
• PR feed goes to #pr-feed, not #general

Decisions (2)
• Use Neon for prod DB
• Weekly digest every Monday 10:00

Action items (3)
`#14` @Likhith: wire GitHub webhook · due 20 Dec
`#15` @Pragathi: digest formatter · due 22 Dec
`#16` "Rahul" (unmatched): update README · no due date
────────────────────────────────────────────────────────
Uploaded by Khushi · 42 min audio              [All actions]
```

### 4.7 `/meeting actions`
Grouped as **Overdue** (`ERROR` dot), **Due this week** and **Later / no date**. Each line reads `#id task · due <t:…:R> · [meeting](link)`. The footer shows counts, e.g. "5 open · 2 overdue".

### 4.8 `/digest`
```
Charon · Weekly Digest                             [DIGEST]
9 – 15 Dec 2026
────────────────────────────────────────────────────────
Highlights
• Hybrid retrieval merged in pluto ([#42](…))
• Decision: Neon for production DB ([link](…))

Shipped (4)        Opened PRs (6)     New issues (3)
#42 pluto …        #44 dn-orbit …     #91 pluto …

Meetings (1) · Sprint sync, 3 actions ([summary](…))
Active threads · [#project-stack: auth flow](…) (14 replies)
────────────────────────────────────────────────────────
Week 51 · /digest days:7 for a custom window
```

### 4.9 `/optout`
Ephemeral `WARN` embed: "This deletes N indexed messages and stops future indexing." Buttons: **Opt out** (danger) and **Cancel**. Result: a `SUCCESS` embed "Opted out · N messages removed".

---

## 5. Output quality rules for LLM text (enforced in code)

- System prompt: answer only from the provided context; state facts; no preamble or sign-off; no hedging unless the sources conflict (then name both).
- Post-processor `charon/services/clean.py`:
  - strips banned openers and closers ("Great question", "Certainly", "I hope", "Let me know", "In summary", "Overall,");
  - strips URLs not present in the sources;
  - strips markdown headers;
  - collapses whitespace;
  - enforces sentence and character caps.
- Summaries and highlights must contain a noun from the source (PR number, name, date). Lines with none are dropped.
- Golden tests snapshot real outputs. A test fails if any banned phrase appears.

---

## 6. Architecture

### 6.1 `main.py` (project root)
`python main.py` is the only entry point. It:
1. loads settings (`.env` + `config/charon.toml`), validates them and exits with a clear message on any missing value;
2. sets up logging (JSON in production, pretty locally; never logs tokens or message bodies);
3. creates the async DB engine and checks that Alembic is at head (refuses to start otherwise);
4. builds `CharonBot(commands.Bot)`, loads cogs, and runs `setup_hook` → `tree.sync(guild=...)`;
5. starts Uvicorn (FastAPI: `/health`, `/webhooks/github`, `/uploads`) as `uvicorn.Server(...).serve()` **on the same event loop**;
6. starts the scheduler (digest cron, GitHub sync, job runner);
7. runs everything with `asyncio.gather`. On Ctrl+C / SIGTERM it stops the scheduler, closes the bot, stops Uvicorn and disposes the DB (Windows-safe: no `add_signal_handler` there).

### 6.2 Layout
```
main.py
pyproject.toml  uv.lock  .env.example  config/charon.example.toml
Dockerfile  docker-compose.yml  alembic.ini  migrations/
charon/
  settings.py
  bot/
    client.py           # CharonBot, intents, allowed_mentions=none
    embeds.py           # §4, the only place embeds are built
    views.py            # Paginator, ConfirmView
    cogs/ ask.py decisions.py digest.py meeting.py privacy.py admin.py help.py indexing.py
  api/ app.py github_webhook.py uploads.py
  db/ models.py session.py repo/*.py
  integrations/ github.py (GET-only)  llm.py  embeddings.py  transcribe.py
  services/ chunking.py retrieval.py answer.py facts.py decisions.py
            digest.py meetings.py pr_feed.py privacy.py clean.py
  jobs/ scheduler.py queue.py tasks.py
tests/ unit/ integration/ golden/ fixtures/
```
Cogs parse input → call a service → hand a dataclass to `embeds.py`. Services have no `discord` imports.

### 6.3 Stack
Python 3.12 · `uv` · `discord.py` 2.x · FastAPI + Uvicorn · PostgreSQL 16 + pgvector (Docker locally, Neon in production) · SQLAlchemy 2 async + asyncpg + Alembic · APScheduler + a Postgres `jobs` table · `httpx` · **Gemini API via `google-genai`** (answers, summaries, structured JSON, audio transcription, and `gemini-embedding-2` at 768 dims for search) · `pydantic` / `pydantic-settings` · ruff · mypy · pytest + pytest-asyncio.

### 6.4 Tables
`repos, prs, issues, commits` (facts) · `sources, chunks` (search; `embedding vector(N)` HNSW, `tsv` GIN) · `channels` (allowlist + backfill cursor) · `optouts` · `meetings, action_items, decisions` · `pr_posts` (PR → first message id, delivery ids) · `digests` · `jobs`.

---

## 7. Phases

Each phase ends with tests green, ruff and mypy clean, and a live check in the **test guild**.

| # | Phase | Delivers | Est. |
|---|-------|----------|------|
| 0 | Skeleton | `main.py`, settings, logging, Docker Postgres, Alembic, CI, `CharonBot` online, `/help`, `/admin status`, `embeds.py` tokens + builders + paginator | 3 d |
| 1 | Search core | chunker, embedding provider, hybrid retrieval, `clean.py`, retrieval golden tests | 4 d |
| 2 | Discord + privacy | allowlist, live and backfill indexing, edits/deletes, `/admin channels`, `/optout` `/optin` | 3 d |
| 3 | GitHub | GET-only client, App auth, facts tables, incremental + nightly sync, `/admin reindex` | 4 d |
| 4 | `/ask` | fact router, evidence gate, grounded answer, ask embeds, rate limit + cache, eval set (25 questions) | 4 d |
| 5 | Meetings | `/meeting upload`, transcription, extraction, owner/date resolution, `summary/list/actions/done` | 6 d |
| 6 | `/decisions` | `#decisions` intake, meeting + label sources, supersede logic, paginated embed | 3 d |
| 7 | PR feed | webhook + HMAC + idempotency, threaded replies, filters, polling fallback | 2 d |
| 8 | `/digest` | deterministic sections, highlights, weekly cron, no double post | 3 d |
| 9 | Release | security pass, limits/backoff, admin alerts channel, Dockerfile, deploy, prod-guild acceptance | 4 d |

About 6 weeks for one developer. After phases 0–1, phases 2, 3 and 7 can run in parallel.

---

## 8. Testing
- **Unit:** chunking, router, evidence gate, `clean.py`, date and owner resolution, HMAC, embed limits (every builder is tested against Discord's caps).
- **Integration (Docker Postgres):** migrations, retrieval filters, opt-out purge, webhook idempotency, jobs surviving restarts.
- **Golden:** snapshot embeds as JSON for fixture inputs. LLM calls are replayed from recorded fixtures, with no live calls in CI.
- **Manual:** a per-phase checklist run in the test guild.

---

## 9. Lessons from the old TS repo (behaviour only)
1. **Use one embedding model for every source.** The old repo embedded transcripts with a different model than `/ask` queried with, so transcript search silently failed.
2. **Apply filters inside the vector/FTS query.** Use `websearch_to_tsquery` (their `plainto_tsquery` ANDed every term), and HNSW rather than IVFFlat with default probes.
3. **Answer counts and lists from SQL.** That was the most reliable part of their `/ask`.
4. **Use an allowlist only.** Never index the bot's own channel.
5. **Fix the upload endpoint bugs:** the route was double-mounted (`/upload/upload`), the token compare was not constant-time, and every audio file was labelled `audio/mpeg`.
6. **Use durable jobs, not in-memory timers.**
7. **Watch the scope history.** They cancelled PR notifications (the Takoyaki bot already posts them) and deferred meetings and `/decisions`. This plan brings them back, see D5.

---

## 10. Open decisions

| ID | Question | Options | Needed by |
|----|----------|---------|-----------|
| D1 | LLM + embeddings provider | **Decided 2026-12-19: Gemini** (free tier to start; check its data-use terms before indexing real messages) | Phase 1 |
| D2 | Transcription | **Decided 2026-12-19: Gemini audio** (speaker labels + JSON) | Phase 5 |
| D3 | Upload size / length cap | Discord's attachment limit depends on the server's boost level | Phase 5 |
| D4 | Keep audio after transcription? | No (default) · object storage | Phase 5 |
| D5 | PR feed vs Takoyaki bot | Replace it · separate channel · skip live feed, digest only | Phase 7 |
| D6 | Hosting with a public HTTPS URL | Azure (prior plan) · VPS | Phase 7 |
| D7 | Initial indexed channels | Reuse `#project-stack #resources #announcements #meeting-plans #decisions` or a new list | Phase 2 |
| D8 | Database | New Neon project (recommended) · new schema in the existing one | Phase 0 |
| D9 | Digest day, time and channel | Default Monday 10:00 IST, `#charon` | Phase 8 |
| D10 | Name → member alias table owner | Who maintains it | Phase 5 |

---

## 11. Status (2026-12-19)

All ten phases are built and tested (ruff and mypy clean). Running
locally against a test server; not yet deployed.

| Phase | State |
|-------|-------|
| 0 Skeleton | Done |
| 1 Search core | Done (Gemini embeddings, hybrid search, daily-quota pause) |
| 2 Discord + privacy | Done |
| 3 GitHub | Done (org or personal account; facts tables; live data in overviews) |
| 4 `/ask` | Done (facts, exact lookups, grounded answers, repo overview with banner, Gemini → Groq → OpenRouter) |
| 5 Meetings | Done (Gemini audio, Groq Whisper fallback, durable jobs) |
| 6 `/decisions` | Done (#decisions, meetings, `decision` label; superseding) |
| 7 PR feed | Done (polling now; signed webhooks ready) |
| 8 `/digest` | Done (weekly post + on demand, activity chart) |
| 9 Release | Done except the deploy itself: security pass, cooldowns, admin alerts, Dockerfile, runbook |

Decisions taken:

| ID | Outcome |
|----|---------|
| D1 | Search embeddings: Cloudflare Workers AI (EmbeddingGemma 2, free). Chat: Groq → OpenRouter; meetings: Gemini → Groq → OpenRouter |
| D2 | Gemini audio with speaker labels; Groq Whisper fallback |
| D3 | 25 MB default (`UPLOAD_MAX_MB`) |
| D4 | Audio deleted after transcription |
| D7 | Chosen per server with `/admin channels add` or `[channels] indexed` |
| D9 | Monday 10:00 local, configurable in `[digest]` |
| D10 | `[aliases]` in `config/charon.toml`, kept by server admins |

Still open: **D5** (replace Takoyaki's PR posts or not; each server opts in by having a
feed channel), **D6** (where to host; see docs/RUNBOOK.md), **D8** (Neon vs the bundled
Postgres in production).
