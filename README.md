# Charon

Charon is DevNation's Discord bot. It reads the team's GitHub repositories, chosen
Discord channels and uploaded meetings, and answers questions about them with links to
where each answer came from.

## What it does

| Command | What you get |
|---------|--------------|
| `/ask question [repo] [source]` | A short answer with up to three source links. Counts and lists come straight from GitHub data; "tell me about *repo*" gives a full overview with a generated banner. |
| `/decisions [topic] [since]` | The decision log, newest first. Later decisions mark earlier ones on the same subject as superseded. |
| `/digest [days]` | What happened lately: merged and open PRs, issues, decisions, meetings, busiest conversations, and an activity chart. Also posted every Monday. |
| `/meeting upload` | Upload a recording or transcript; get a summary, decisions and action items with owners and due dates. |
| `/meeting actions` · `summary` · `list` · `done` | Track and close action items. |
| `/optout` · `/optin` | Stop Charon indexing your messages (and delete what it has), or start again. |
| `/help` | The commands available to you. |
| `/admin status` · `channels` · `reindex` | Health, which channels are read, and a manual re-sync (Manage Server only). |

It also posts PR updates to a feed channel (each PR as one thread), a weekly digest,
and alerts for problems an admin should know about.

Charon never writes to GitHub, never edits anyone's messages, never pings `@everyone`,
and only answers from what it has indexed.

## Quick start (local)

Needs Python 3.12+, [uv](https://docs.astral.sh/uv/) and Docker.

```bash
uv sync
cp .env.example .env              # then fill in DISCORD_TOKEN, DISCORD_GUILD_ID, GEMINI_API_KEY
docker compose up -d db           # Postgres with pgvector
uv run alembic upgrade head
uv run python main.py
```

Optional: copy `config/charon.example.toml` to `config/charon.toml` to set channel IDs,
indexed channels, name aliases for meetings, and PR feed and digest options. Without
it, Charon looks for channels by name (`decisions`, `pr-feed`, `digest`, `alerts`).

## Running in production

```bash
docker compose --profile app up -d --build
```

See [docs/RUNBOOK.md](docs/RUNBOOK.md) for deploying to a server, GitHub webhooks,
backups, quotas and troubleshooting.

## Development

```bash
uv run ruff check . && uv run ruff format --check .
uv run mypy
uv run pytest                     # unit tests, plus integration tests when Postgres is up
```

`CLAUDE.md` holds the conventions; `PLAN.md` the design and its decisions.
