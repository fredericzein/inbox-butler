# Inbox Butler

A personal morning assistant. It reads my Gmail, uses an LLM to work out what needs doing, and
sends me **one Telegram session** each morning. Nothing happens until I tap a button: approved
items go to Todoist, Gmail drafts or Google Calendar. **The bot never sends an email.**

Single user, runs locally on my Mac. Built step by step with Claude Code (see `PLAN.md` for v1,
`PLAN_V2.md` for v2).

## What a morning looks like

I send `/morning` to the bot in Telegram. It answers with:

1. **☀️ Brief** (read-only): today's Todoist tasks, today's calendar events, drafts waiting to be sent.
2. **📝 To-dos**: tasks found in new email. **[Add]** asks for a deadline, then creates the
   Todoist task. **[Update]** changes an existing task's date or title.
3. **✉️ Replies**: emails that need an answer from me. **[Approve]** writes a draft *inside the
   same Gmail thread* and adds a task "Send reply to <name>". I edit and send it myself.
4. **📅 Calendar**: events, deadlines and RSVPs from email. Already on my calendar → skipped;
   overlaps → ⚠️ warning. **[Add to calendar]** adds it with no guests and no notifications.
5. **🔔 Follow-ups**: emails I sent 3–14 days ago that still have no answer. **[Add task]**
   adds "Follow up with <name>" to Todoist.

Every item also has **[Skip]**. Each section shows at most 5 items and ends with **[Next ▶]**.
Untapped items come back the next day marked "↩︎ from <day>", for up to 3 days.

## How it works

```
Gmail (inbox + sent) ─► extract (MIT Parley LLM, strict JSON) ─► dedup ─► Telegram session
                                                                             │ tap
                                         Todoist / Gmail draft / Calendar ◄──┘
```

| File | What it does |
|---|---|
| `butler/bot.py` | Telegram bot: commands, the sectioned session, button handlers (entry point) |
| `butler/pipeline.py` | fetch → extract → dedup → calendar check, shared by the bot and `run_once.py` |
| `butler/gmail_client.py` | read email, create drafts (there is no send function) |
| `butler/extractor.py` | one Parley call per email → to-dos, replies, events |
| `butler/replies.py` | writes the reply draft, only after Approve |
| `butler/calendar_client.py` | read my events, add approved ones |
| `butler/followups.py` | finds sent emails still waiting for an answer |
| `butler/brief.py` | the read-only morning brief |
| `butler/dedup.py` | never proposes the same thing twice |
| `butler/db.py` | local SQLite (`butler.db`): IDs, proposals, decisions, sessions |
| `butler/todoist_client.py` | list, create and update Todoist tasks |
| `butler/google_auth.py` | one Google login for Gmail + Calendar |
| `scripts/run_once.py` | run the pipeline once (`--dry-run` prints instead of sending) |
| `scripts/trial_report.py` | read-only check of a morning for the trial log (`trial_log_v2.md`) |

## Safety and privacy rules

- **Nothing is written anywhere without an explicit tap.** `--dry-run` writes nothing.
- **Never sends email, never answers invitations, never changes existing events.**
  `tests/test_no_send.py` scans the code for any send/patch/delete call and also runs every
  approve path against a strict fake Google that fails on anything unsafe.
- Telegram shows only the sender's name and a one-line summary, never email text or subjects.
- The database stores IDs and my decisions, not email bodies or draft text. Logs show IDs only.
- Every task links back to its email: `https://mail.google.com/mail/u/0/#all/<threadId>`.
- Secrets live only in `.env`, `credentials.json` and `token.json`, all git-ignored.

## Setup

Needs Python 3.12 and [uv](https://docs.astral.sh/uv/).

```bash
uv sync
```

**Secrets.** Each one is typed into a hidden prompt and saved to `.env`. Never paste them anywhere else.

```bash
./scripts/set_secret.sh TELEGRAM_BOT_TOKEN
./scripts/set_secret.sh TELEGRAM_CHAT_ID
./scripts/set_secret.sh TODOIST_TOKEN
./scripts/set_secret.sh PARLEY_API_KEY
./scripts/set_secret.sh MY_NAME
./scripts/set_secret.sh MY_EMAIL
```

`PARLEY_MODEL` is optional. Check a value is set without showing it:

```bash
./scripts/set_secret.sh --check TODOIST_TOKEN
```

**Google.** Put the OAuth desktop client file in the project as `credentials.json`, then log in
once (a browser opens; scopes: `gmail.readonly`, `gmail.compose` for drafts, `calendar.events`):

```bash
uv run python -m butler.google_auth
```

## Running it

Start the bot and leave the terminal open (Ctrl+C stops it):

```bash
uv run python -m butler.bot
```

Then in Telegram: `/morning` (brief + all sections), `/checknew` (sections only),
`/checkexisting` (my open Todoist tasks), `/help`.

Try it without sending or writing anything:

```bash
uv run python scripts/run_once.py --dry-run
```

Use the saved sample emails instead of Gmail:

```bash
uv run python scripts/run_once.py --dry-run --fixtures
```

Each module also runs on its own as a smoke test, e.g. `uv run python -m butler.brief`.

## Tests

```bash
uv run pytest
```

Telegram, Gmail, Calendar, Todoist and Parley are all faked; nothing real is touched.

## Status

- v1 (to-dos only) and v2 milestones M1–M5 and M7 (follow-ups) are done.
- M6, the three-morning trial, is in progress: `trial_log_v2.md`.
- Later: my MIT inbox (waiting on IS&T), and hosting with an automatic 7:30 run.
