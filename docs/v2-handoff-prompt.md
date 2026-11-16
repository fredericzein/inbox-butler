# Inbox Butler v2: starting prompt

Paste everything below the line into the first message of the new v2 session.
Attach the v1 folder (`~/code/inbox-butler`) to that session as a **read-only reference**.

---

CONTEXT
I built Inbox Butler v1, a personal agent that runs on my Mac. The code is in the attached folder
`~/code/inbox-butler` (READ-ONLY reference: never edit it, never copy its secret files).
v1 works end to end: Steps 0–6 of its PLAN.md are done and committed. Step 7 (daily schedule +
launchd) was written but not installed, because the Mac sleeps/turns off and I want the digest
every morning regardless. So I'm building v2 as a cloud version in this NEW folder.

I'm a beginner with Claude Code. Prefer simple, readable code over clever code. Explain
non-obvious decisions in one or two sentences.

WHAT THE BOT DOES (same in v2)
Every morning: read my new Gmail (Primary inbox only, since the last successful run; first
run = last 24h), ask an LLM to extract to-dos while comparing them against my open Todoist
tasks, send ONE Telegram digest with buttons, and write to Todoist ONLY what I approve.
Pipeline: fetch → extract → dedup → propose (Telegram) → approve (tap) → act (Todoist).
Single user (me).

v2 ARCHITECTURE (the goal)
- Hosting: Vercel, Python serverless functions.
- Telegram: WEBHOOK (Telegram calls my Vercel URL) instead of v1's long polling.
- Schedule: Vercel Cron calls a protected endpoint at 07:30 America/New_York (cron is UTC: handle DST).
- Database: Supabase Postgres instead of v1's local SQLite file.
- Everything else (Gmail API, MIT Parley LLM, Todoist API, the prompt, the dedup rules,
  the Telegram UX) carries over from v1.

BEHAVIOUR TO KEEP EXACTLY (all tested and approved in v1)
1. Gmail: API + OAuth desktop client, scope gmail.readonly, query
   `in:inbox category:primary after:<unix ts>`. Body = text/plain part, else HTML with
   tags/style/script stripped, whitespace collapsed, trimmed to 3000 chars.
   See v1 `butler/gmail_client.py`.
2. Emails from todoist.com are skipped in code before the LLM (Todoist's own reminder emails
   otherwise produced duplicates of finished tasks).
3. LLM: MIT Parley (OpenAI-compatible, base URL https://parley.api.mit.edu/v1, `openai` package),
   model from PARLEY_MODEL (default openai/gpt-5.6-terra), response_format json_schema strict.
   Read v1 `docs/parley.md` (content filter = 200 with finish_reason "content_filter"; handle
   finish_reason "length"). ONE call per email. Validate the JSON in code anyway; on failure
   retry once, then skip that email and log only its ID.
4. Strict schema can't hold a free-form object, so "changes" is fixed: {"title": str|null,
   "due_date": str|null}. Validation: action in new/update, non-empty title, dates YYYY-MM-DD,
   confidence 0–1, update task_id must be an open task, drop update "changes" that equal the
   current value, drop updates that change nothing. Trust our own email/thread IDs, not the model's.
   Copy the extraction prompt VERBATIM from v1 `butler/extractor.py` (PROMPT_TEMPLATE;
   also PLAN.md section C). It was tuned on my real emails: newsletters, receipts, job alerts,
   sign-in codes and security alerts are ignored; bills with an amount due ARE to-dos.
5. Dedup (v1 `butler/dedup.py`), leaning towards "different" on purpose, because a wrong
   duplicate silently loses a to-do while a missed one costs only one Skip tap:
   - new: same task only if the NUMBERS in both titles match exactly AND ≥70% of meaningful
     words overlap (lowercase, stopwords removed). Compared against open Todoist tasks, proposals
     from the last 30 days (any status) and earlier items in the same batch.
     ("problem set 3" ≠ "problem set 4"; "Pay bill" ≠ "Pay Conservice bill").
   - update: same task_id + same changes within 30 days = duplicate (even if I skipped it).
   - Dropped items are LISTED at the end of the digest ("🔁 Skipped as duplicate: X ≈ Y").
   Port the 9 example pairs in dedup.py's smoke test as tests.
6. Digest: header "📬 Inbox Butler · <date> · N items". If nothing: "Nothing today ✅".
   One message per item, HTML parse mode, every email field html-escaped, link previews off.
   - New: 📝 title / 📅 Due: <date> (suggested) / ✉️ sender + subject / 💬 reason / 🔗 Open email
     → [✅ Add] [⏭ Skip]
   - Update: 🔄 Update: <task> / 📅 Due: Fri 16 Oct → Sun 1 Nov (and/or ✏️ title before → after)
     → [🔄 Update] [⏭ Skip]
7. After Add, ALWAYS ask for the deadline by editing the same message: [⭐ <suggested> (suggested)]
   (only if the LLM gave one) [Today] [Tomorrow] [This Fri (date)] [Next Mon (date)] [No date]
   [⏭ Skip], OR I can type a date ("next thursday"), which is sent to Todoist as due_string.
   A typed date applies to the most recent proposal awaiting a date. Dates are computed at tap time.
   Then create the task and edit the message to "Added ✅ (due <date>)".
8. Update applies in ONE tap (no date picker: the change is the date), only the listed fields.
   Todoist 404 → "The task no longer exists."
9. Statuses: pending → awaiting_date → approved; pending/awaiting_date → skipped.
   Every status change is ONE conditional UPDATE ... WHERE status IN (...) and the action only
   proceeds if exactly one row changed. That is what makes double taps safe. On a Todoist error,
   move the status back. (Telegram also retries webhooks, so this matters even more in v2.)
10. callback_data ≤ 64 bytes: only `add:<id>`, `skip:<id>`, `upd:<id>`, `due:<id>:<choice>`;
    the full proposal lives in the database.
11. Todoist: unified API v1, base https://api.todoist.com/api/v1 (REST v2 is retired).
    List: GET /tasks with cursor pagination. Create: POST /tasks without project_id → Inbox.
    Update: POST /tasks/{id}. Description = reason + "\n\n📧 " + email link
    `https://mail.google.com/mail/u/0/#all/<threadId>`.
12. Bot commands, answered ONLY for my TELEGRAM_CHAT_ID: /checknew (run now on new mail),
    /checkexisting (open tasks sorted by due, ⚠️ overdue, split at 4000 chars), /help;
    registered with set_my_commands.
13. A run counts as successful only after the digest is sent. Then: mark the processed email IDs
    (not the failed ones) and store the run's START time as the next "since". Only one run at a time.
14. On a failed run, warn me in Telegram at most once a day.

HARD RULES (unchanged from v1)
- NOTHING is written to Todoist without an explicit button tap.
- Never propose a task that already exists in Todoist or was already proposed before.
- Every task includes the source email link.
- Never log email bodies or LLM replies; log IDs, subjects and counts only.
- Don't log request URLs: Telegram API URLs contain the bot token (keep httpx logging at WARNING).
- Every module runnable alone for testing; a --dry-run mode that never writes to Todoist,
  Telegram or the database.

SECRETS RULE (highest priority; adapted for the cloud)
- I NEVER paste passwords, API keys, tokens or logins into the chat. Never ask me to.
- Never open, read, cat or grep `.env`, `credentials.json` or `token.json`.
- Locally, secrets go in `.env` via `./scripts/set_secret.sh NAME` (copy that script from v1;
  `--check NAME` prints only set/missing). For Vercel, give me the exact `vercel env add NAME`
  command to run MYSELF (it prompts for the value). Never pass secret values on a command line.
- Secrets are never hard-coded, printed, logged, put in fixtures or committed. `.gitignore` must
  list `.env*`, `credentials.json`, `token.json` and `tests/fixtures/real_*` from the first commit.
  Before every git add/push, run `git status` and confirm no secret file is staged.
- This folder must NOT be inside iCloud/Dropbox/Google Drive.
- Needed: TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, TODOIST_TOKEN, PARLEY_API_KEY, PARLEY_MODEL,
  MY_NAME, MY_EMAIL, plus new ones for v2: Supabase URL/key, a TELEGRAM_WEBHOOK_SECRET,
  a CRON_SECRET, and the Gmail OAuth refresh token / client info (decide with me how to store
  these safely in Vercel instead of token.json).

NEW v2 SECURITY REQUIREMENTS (the URL is public)
- The webhook must reject any request without the correct `X-Telegram-Bot-Api-Secret-Token`
  header (set via setWebhook's secret_token).
- The cron endpoint must reject requests without the CRON_SECRET.
- Still ignore every chat except TELEGRAM_CHAT_ID.
- Use Supabase from the server only (service key in Vercel env vars, never in a browser).
  Enable Row Level Security with no public policies.

THINGS TO VERIFY BEFORE BUILDING (don't assume; check current docs and tell me)
- MIT data-risk rules: may email content pass through Vercel and may proposal data
  (sender, subject, title) be stored in Supabase? I check this first. If the answer is no, we stop.
- Vercel: Python runtime support, max function duration on my plan (a run is ~15 sequential
  Parley calls ≈ 1 min, so consider running them in parallel with a small limit), and cron
  precision on the free plan (it may only promise "within the hour").
- Supabase free plan: does it pause inactive projects, and after how long?
- Telegram webhook: reply quickly; Telegram retries on errors/timeouts, so handlers must be
  safe to run twice (see rule 9).

LESSONS FROM v1 (avoid these again)
- Todoist may silently ignore an unparseable due_string and create the task with no date. Show
  "(no date)" so I notice, or check `due` in the response and warn me.
- Long-running work must not block button handling.
- Fixtures: v1 `scripts/save_fixtures.py` saved my last 15 Primary emails as
  `tests/fixtures/real_*.json` (git-ignored). I'll copy those into this folder myself. Use them
  with the dry-run to confirm v2 gives the same results as v1:
  1 proposal ("Pay Conservice utility bill", or an update to it if that task is open),
  14 ignored, both todoist.com emails filtered out.

HOW WE WORK
- Create PLAN.md (master checklist with milestones and DONE WHEN checks) and CLAUDE.md (these
  decisions and rules), and commit after every verified milestone.
- Suggested milestones: (0) setup + data-risk check + accounts; (1) port clients + extractor +
  dedup and match v1 on fixtures in dry-run; (2) Supabase schema + db layer; (3) webhook + digest +
  buttons + deadline picker on Vercel; (4) cron 07:30 + /checknew + run memory; (5) updates;
  (6) three-morning trial.
- Before any outward-facing or hard-to-undo step (deploying, setting the webhook, writing to
  Todoist), tell me first.

DONE WHEN (overall)
With my laptop OFF, a digest arrives in Telegram between 7:30 and 8:00 (or exactly 7:30 if the plan
allows), and Add → deadline, Update and Skip all work from my phone, with the same results as v1.

Before coding: read the attached v1 folder (CLAUDE.md, PLAN.md, butler/, docs/parley.md), then
tell me your plan in 5–8 bullets, list the accounts and secrets I'll need to set up, and ask
anything unclear.
