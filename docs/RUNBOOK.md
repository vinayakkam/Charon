# Charon runbook

How to deploy, configure and look after Charon.

## 1. What runs where

One process (`main.py`) runs three things on one event loop:

- the **Discord bot** (commands, channel reading, posting),
- a small **HTTP API** on port 8000 (`/health`, `/ready`, `/webhooks/github`),
- a **scheduler** (GitHub sync every 30 min and nightly, PR feed checks, the weekly
  digest, decision catch-up) and a **job worker** for meetings, decisions and webhooks.

State lives in **PostgreSQL with pgvector**. Uploaded audio is kept only until it's
transcribed; nothing else is stored on disk.

Run exactly **one** Charon per Discord bot token. Two would answer every command twice.

## 2. Accounts and keys

| Setting (`.env`) | Where it comes from | Needed for |
|------------------|---------------------|------------|
| `DISCORD_TOKEN`, `DISCORD_GUILD_ID` | Discord Developer Portal → Bot; server ID | Everything |
| `GEMINI_API_KEY` | Google AI Studio | Meetings: transcripts and summaries |
| `CLOUDFLARE_ACCOUNT_ID`, `CLOUDFLARE_API_TOKEN` | Cloudflare dashboard → AI → Workers AI → REST API | Search embeddings (`EMBEDDING_PROVIDER=cloudflare`) |
| `GROQ_API_KEY`, `OPENROUTER_API_KEY` | console.groq.com, openrouter.ai | Fallbacks when Gemini is busy (optional) |
| `GITHUB_TOKEN` | GitHub → Settings → Developer settings → Fine-grained token, *Public repositories (read-only)* | 5,000 GitHub requests/hour instead of 60 |
| `GITHUB_ORG` | Organisation or personal account to index | GitHub features |
| `GITHUB_WEBHOOK_SECRET` | Any long random string, also entered on GitHub | Instant PR updates (optional) |
| `DATABASE_URL` | `postgresql+asyncpg://…` (Neon or the bundled Postgres) | Everything |

Discord bot setup: Guild Install with `bot` + `applications.commands`; permissions
View Channels, Send Messages, Send Messages in Threads, Embed Links, Attach Files, Read
Message History. Turn on the **Message Content** and **Server Members** intents.

Never commit `.env`, `config/charon.toml` or key files; they are git-ignored.

## 3. Deploying

### Option A: one server with Docker (simplest)

On any Linux VM (Azure, a VPS, a spare machine) with Docker installed:

```bash
git clone <your repo> charon && cd charon
cp .env.example .env            # fill it in
cp config/charon.example.toml config/charon.toml   # optional
docker compose --profile app up -d --build
docker compose logs -f charon   # watch it come online
```

This runs Charon and its own Postgres. Migrations apply automatically on every start.
Containers restart on failure and on reboot (`restart: unless-stopped`).

### Option B: Docker with Neon (managed Postgres)

Create a Neon project, enable the `vector` extension (Charon's first migration does
`CREATE EXTENSION IF NOT EXISTS vector`), put its URL in `DATABASE_URL` (with the
`postgresql+asyncpg://` prefix) and run only the image:

```bash
docker build -t charon .
docker run -d --name charon --restart unless-stopped --env-file .env -p 8000:8000 \
  -v "$PWD/config:/app/config:ro" charon
```

### Updating

```bash
git pull
docker compose --profile app up -d --build
```

The old container gets SIGTERM and shuts down cleanly (30 s grace); running jobs are
resumed by the new one.

## 4. GitHub webhooks (instant PR updates)

Polling every 5 minutes works without this. Webhooks make updates instant and add
review requests.

1. Charon must be reachable over **HTTPS** at a public address, e.g. behind Caddy or
   nginx on the server, or a tunnel. Point it at port 8000.
2. Set `GITHUB_WEBHOOK_SECRET` in `.env` and restart Charon.
3. On GitHub (the org, or each repo) → Settings → Webhooks → Add webhook:
   - Payload URL: `https://your-host/webhooks/github`
   - Content type: `application/json`
   - Secret: the same value as `GITHUB_WEBHOOK_SECRET`
   - Events: *Let me select* → **Pull requests**
4. GitHub sends a ping; its delivery should show **200 pong**.

Unsigned or wrongly signed requests get 401; repeated deliveries are ignored.

## 5. Channels Charon uses

Set IDs in `config/charon.toml` under `[channels]`, or let Charon find them by name.

| Purpose | Config key | Found by name containing |
|---------|-----------|--------------------------|
| Answers, meeting summaries | `output` | (else the channel the command ran in) |
| Indexed for search | `indexed` list, or `/admin channels add` | — |
| Decision log | `decisions` | `decision` |
| PR updates | `pr_feed` | `pr-feed`, `pull-request`, `github` |
| Weekly digest | `digest` | `digest` (else `output`) |
| Admin alerts | `alerts` | `alert`, `bot-log` |

Only public channels (visible to @everyone) are ever read. Charon's own channels are
never indexed.

## 6. Quotas and limits

- **Who does what**: search embeddings come from Cloudflare Workers AI (EmbeddingGemma 2,
  free daily allowance of 10,000 neurons, about 65 million tokens; resets 00:00 UTC).
  Answers, overviews, decisions and digest highlights use `CHAT_PROVIDERS` (Groq, then
  OpenRouter). Meetings use `MEETING_CHAT_PROVIDERS` (Gemini first) and Gemini audio.
- **Changing the embedding model** (provider, model or size) needs a re-index; Charon
  refuses to start on a mismatch. Stop Charon, change `.env`, then run
  `uv run python -m scripts.switch_embeddings --yes` and start it again.
- If embeddings ever pause, `/ask` uses keyword search and `/admin status` shows when
  they resume; answers, summaries and overviews keep working.
- **GitHub**: with a token, 5,000 requests/hour; unchanged data is served from cache and
  doesn't count.
- **Per-member cooldowns**: `/ask` 5/min, `/decisions` 5/min, `/digest` 2/min,
  `/meeting upload` 3 per 10 min, `/admin reindex` once per 5 min per server.
- **Uploads**: `UPLOAD_MAX_MB` (default 25). Gemini accepts up to an hour of audio.

## 7. Watching it

- `GET /health` → 200 while the process is up. `GET /ready` → 200 when the database answers.
- `/admin status` in Discord: database, scheduler, AI chain, GitHub sync, index size.
- **Alerts** go to the alerts channel: background jobs that gave up, GitHub sync errors,
  indexing paused, rate limits, failed commands, PR feed or digest failures. Each kind is
  posted at most once every 6 hours.
- Logs are one line per event; in production (`ENV=production`) they're JSON.
  They never contain tokens or message text.

## 8. Backups

- **Neon**: point-in-time restore is built in; check the retention on your plan.
- **Bundled Postgres**: dump daily, e.g. with cron:

  ```bash
  docker exec charon-db pg_dump -U charon -Fc charon > backup-$(date +%F).dump
  ```

  Restore into an empty database:

  ```bash
  docker exec -i charon-db pg_restore -U charon -d charon --clean < backup-2026-12-19.dump
  ```

Everything in the index can be rebuilt from GitHub and Discord (`/admin reindex`); the
things that can't are meetings, action items and decisions. Those are what backups
protect.

## 9. Troubleshooting

| Symptom | Likely cause | Fix |
|---------|--------------|-----|
| Bot offline | Process stopped, or bad token | `docker compose logs charon`; reset the token if "Discord rejected DISCORD_TOKEN" |
| Commands missing | Not synced to this server, or Discord's cache | Check `DISCORD_GUILD_ID`; Ctrl+R in Discord |
| "Can't reach the database" | Postgres down or wrong URL | `docker compose ps`; check `DATABASE_URL` |
| "Database is at revision X" | Migrations not applied | `alembic upgrade head` (the image does this on start) |
| `/ask` says "keyword search only" | Gemini embedding quota used up | Wait for the reset; see section 6 |
| A feature never posts | Its channel wasn't found | Look for "No … channel" in the log; set the ID in `config/charon.toml` |
| Every answer twice | Two Charons running with one token | Stop the extra one |
| Webhook deliveries fail with 401 | Secret mismatch | Make `GITHUB_WEBHOOK_SECRET` and GitHub's secret identical |

## 10. Security notes

- Read-only to GitHub, enforced in code (any non-GET request raises) and by the token.
- Never edits or deletes others' Discord messages; mentions are disabled bot-wide.
- Webhooks: HMAC-SHA256 checked in constant time; 10 MB cap; duplicates ignored.
- Opting out deletes a member's indexed messages and decisions and blocks new ones;
  search filters opted-out authors in SQL as a second guard.
- Model output is constrained: answers only cite retrieved sources, links the model
  writes are removed, structured output is validated, and filler is stripped. Indexed
  text could still contain instructions aimed at the model ("ignore previous…"); these
  guards limit what such text can do, but answers should be read as summaries of
  sources, which they link.
