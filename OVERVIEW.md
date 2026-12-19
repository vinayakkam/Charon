# Charon: What It Is and What We Need to Build

## In one line
Charon is a Discord bot that remembers everything DevNation does, across GitHub, Discord
and meetings, so members can just ask it instead of digging through messages.

---

## The problem
Our project information is spread out:
- code, PRs and issues are on **GitHub**;
- discussions and decisions are buried in **Discord channels**;
- what was agreed in **meetings** is lost unless someone takes notes.

New members don't know where to look, and old members forget what was decided.

## What Charon does

### 1. Reads our GitHub
Charon reads all public Ajiet-DevNation repos: READMEs, PRs, issues and commits. It checks
for changes every 30 minutes.

### 2. Reads chosen Discord channels
It only reads the channels admins pick (e.g. `#project-stack`, `#decisions`). It never reads
private channels, voice, or its own channel.

### 3. Takes meeting recordings
Someone uploads a meeting recording or transcript with `/meeting upload`. Charon turns the
audio into text and stores it. The audio file is then deleted.

### 4. Answers questions: `/ask`
> **/ask** how do meeting reminders work?

Charon gives a short answer (2–3 sentences) with links to where it found it. If it can't
find anything, it says "Not in DevNation's records". It never makes things up.

### 5. Finds past decisions: `/decisions`
> **/decisions** database

Charon lists what was decided about that topic, with the date and a link to the message or
meeting. If a decision was later changed, it shows the newer one and marks the old one as
replaced.

### 6. Weekly digest: `/digest`
Every Monday morning Charon posts what happened last week: PRs merged, new issues, decisions
made, meetings held and busy discussions. Anyone can also ask for it any time with `/digest`.

### 7. PR notifications
When someone opens, merges or closes a PR, Charon posts a neat card in the PR channel.
All updates for the same PR stay together as one conversation.

### 8. Meeting summaries and to-do lists
After a meeting upload, Charon posts:
- a short summary (3–5 points);
- the decisions made;
- **action items**: who has to do what, and by when.

> **/meeting actions** shows your pending tasks.
> **/meeting done** marks a task finished.

### 9. Privacy: `/optout`
Any member can run `/optout`. Charon deletes everything it stored from their messages and
stops reading them. `/optin` turns it back on.

---

## How it should look and feel
- **Clean cards (embeds)**, not walls of text. Each feature has its own colour; PR cards use
  GitHub's colours (green = open, purple = merged, red = closed).
- **Short and to the point.** No "Great question!", no fluff, no emoji spam. Just facts,
  names, dates and links.
- **Never pings everyone.** Charon never uses `@everyone` or `@here`.
- **Long lists get ◀ ▶ page buttons** instead of huge messages.
- **Errors are private** (only you see them) and tell you what to do next.

---

## What needs to be done

We are building Charon **from scratch in Python**. We are not reusing the old TypeScript code,
only learning from its mistakes.

| Step | Work | Result | Time |
|------|------|--------|------|
| 0 | Project setup: `main.py`, database, settings, card (embed) styles | Bot comes online, `/help` works | 3 days |
| 1 | Search engine: store text, find relevant pieces fast | Core of `/ask` and `/decisions` | 4 days |
| 2 | Read Discord channels + `/optout` | Discord messages become searchable | 3 days |
| 3 | Read GitHub repos | Code, PRs and issues become searchable | 4 days |
| 4 | `/ask` | Members can ask questions | 4 days |
| 5 | Meetings: upload, transcribe, summary, action items | Meeting notes and to-dos | 6 days |
| 6 | `/decisions` | Find past decisions | 3 days |
| 7 | PR notifications | Live PR cards in Discord | 2 days |
| 8 | Weekly `/digest` | Monday summary post | 3 days |
| 9 | Testing, security, put it online | Charon live in the real server | 4 days |

**Total: about 6 weeks** for one person. It's faster if steps 2, 3 and 7 are split between
team members after step 1.

---

## What we need from the team

These have to be decided before the matching step starts:

1. ~~Which AI to use~~ **Decided: Gemini** (free plan to start). It handles answers,
   summaries, search and meeting audio → text with one key.
2. ~~How to turn audio into text~~ **Decided: Gemini** (it also labels who is speaking).
3. **Upload size limit** for meeting recordings. *Step 5.*
4. **PR notifications:** the Takoyaki bot already posts PRs. Replace it, use a separate
   channel, or skip this? *Step 7.*
5. **Where to host it** (Azure or another server). It needs a public web address for
   GitHub to send PR updates. *Steps 7 and 9.*
6. **Which channels Charon should read.* Step 2.*
7. **Database:** a fresh Neon database (recommended) or reuse the old one. *Step 0.*
8. **Digest time and channel** (suggested: Monday 10 AM, `#charon`). *Step 8.*
9. **Who keeps the name list**, so Charon knows "Rahul" in a meeting = which Discord member.
   *Step 5.*

## What we need set up (accounts and keys)
- A Discord bot token (and a test server to try things in)
- GitHub App access to Ajiet-DevNation (read-only)
- A database (Neon Postgres)
- A Gemini API key (from Google AI Studio)
- A server to run the bot 24/7

---

*Full technical detail: `PLAN.md`. Rules for developers: `CLAUDE.md`.*
