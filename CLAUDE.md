# Inbox Butler

Personal agent: once a day, read my Gmail, extract to-dos with an LLM, send ONE Telegram digest
with Add/Skip (or Update/Skip) buttons per item, and apply only approved items to my Todoist.
Pipeline: fetch → extract → propose → approve → act. Single user (me). Runs locally on my Mac.

I am a beginner with Claude Code. Prefer simple, readable code over clever code. Explain
non-obvious decisions in one or two sentences when you make them.

## How we work
`PLAN.md` is the master checklist and holds the prompt templates. v1 is done; v2 work follows
`PLAN_V2.md` (its decisions and hard rules apply on top of this file). At the start of a session, check which
step we're on. When a step is verified working, tick its boxes in PLAN.md.

## Decisions (already made — don't re-litigate)
- Language: Python 3.12, dependencies managed with `uv`. Secrets in `.env` (never commit).
- Gmail: Gmail API + OAuth (desktop client, `credentials.json` → `token.json`), scope `gmail.readonly`.
  Google app is set to "In production" so the refresh token doesn't expire after 7 days.
- Email scope: inbox only (no Sent), primary category only, everything since the last successful run
  (timestamp stored in the DB). First run: last 24h.
- LLM: MIT Parley API (see `docs/parley.md` for how to call it). Must return strict JSON.
- Todoist: official Todoist API via my personal API token. New tasks go to the Inbox project.
- Telegram: `python-telegram-bot` with long polling (no webhook).
- Digest: I start it by hand each morning (`/checknew` in Telegram or `scripts/run_once.py`).
  If there are no to-dos, still send "Nothing today ✅".
  Automatic 7:30 scheduling is DEFERRED until we host the app (see PLAN.md Step 7); don't add it.
- Storage: local SQLite file (`butler.db`). Tables: processed Gmail message IDs, proposals
  (short id, type new/update, payload JSON, status pending/awaiting_date/approved/skipped), run log.
- After tapping Add, the bot ALWAYS asks for the deadline (suggested date first, Today, Tomorrow,
  This Fri, Next Mon, No date, or a typed date sent to Todoist as `due_string`).
- Telegram callback_data is limited to 64 bytes → buttons carry only `add:<id>` / `skip:<id>`;
  the full proposal lives in SQLite.

## Secrets rule (highest priority)
- I NEVER paste passwords, API keys, tokens or logins into the chat. Never ask me to.
- When a secret is needed, give me the exact terminal command to run myself, normally
  `./scripts/set_secret.sh VARIABLE_NAME`. It prompts with hidden input and writes the value to `.env`.
- Secrets live ONLY in local files: `.env`, `credentials.json`, `token.json`. Never hard-code
  them, print them, log them, put them in tests/fixtures, or commit them. Code reads them via
  `os.environ` / `python-dotenv`.
- Do not open, read, cat or grep `.env`, `credentials.json` or `token.json`. To check a key is set,
  run `./scripts/set_secret.sh --check VARIABLE_NAME` (prints only "set" / "missing").
- `.gitignore` must always list these files. Before any `git add` or `git push`, run `git status`
  and confirm no secret file is staged.
- The project folder must NOT be inside iCloud/Dropbox/Google Drive (they sync to the cloud).

## Hard rules
- NOTHING is written to Todoist without an explicit button tap.
- Never propose a task that already exists in Todoist or was already proposed before.
- Every task includes the source email link: `https://mail.google.com/mail/u/0/#all/<threadId>`.
- Never log full email bodies to the console or files; log subjects/IDs only.
- Every module must be runnable alone for testing; `--dry-run` must never write to Todoist.

## Layout
- `butler/gmail_client.py`  – fetch emails since a timestamp
- `butler/todoist_client.py` – list open tasks, create task, update task
- `butler/extractor.py`     – Parley call: emails + open tasks → list of proposals (new/update)
- `butler/db.py`            – SQLite helpers
- `butler/dedup.py`         – drop proposals whose title matches an open task / recent proposal
- `butler/followups.py`     – sent emails still waiting for an answer → follow-up proposals (M7)
- `butler/pipeline.py`      – fetch → extract → dedup, shared by run_once.py and /checknew
- `butler/bot.py`           – Telegram digest, button handlers, commands (/checknew,
                              /checkexisting, /help, only for my chat), daily job (entry point)
- `scripts/run_once.py`     – run the pipeline once now (`--dry-run` prints instead of sending)
- `tests/fixtures/`         – sample emails (anonymised) for prompt testing
