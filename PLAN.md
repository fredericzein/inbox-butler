# Inbox Butler — Build Plan (≈12 hours)

## Summary
An agent that runs at 7:30am every day. It reads new Primary-inbox Gmail since the last run, asks
Parley to extract to-dos (comparing against my open Todoist tasks), and sends one Telegram digest
with buttons. Tapping **Add** or **Update** writes to Todoist, and **Skip** discards the item. SQLite
remembers what was already processed and proposed, so nothing is proposed twice.

**Success:** over 3 mornings, at least 3 genuine new to-dos are caught. Every approved item lands correctly
(name, deadline, email link), there are no duplicates, and each digest takes about 5 minutes to clear.

---

## Steps

### Step 0: Setup (30 min)
- [x] **Move the code out of iCloud** (e.g. `~/code/inbox-butler`). iCloud syncs your secrets
      (`.env`, `token.json`) and can corrupt a live SQLite file. Keep the brief here if you like.
      Copy the whole folder, including `CLAUDE.md`, `.gitignore`, `.claude/` and `scripts/` (already
      created), then open a new Claude Code session there.
- [x] `git init`, then install `uv` (`brew install uv`), then `uv init`
- [x] Commit after every working milestone, so you can always roll back what Claude broke.
      Check `git status` first: no secret files should be listed.

### Step 1: Accounts & keys (1–1.5 h). You do this by hand; Claude can guide you.
**Never paste a key into the chat.** Store each one from your own terminal:
`./scripts/set_secret.sh TELEGRAM_BOT_TOKEN` (and the same for `TELEGRAM_CHAT_ID`, `TODOIST_TOKEN`,
`PARLEY_API_KEY`). Drag `credentials.json` into the project folder yourself.
- [x] **Telegram:** message @BotFather, run `/newbot`, and copy the token. Then get your chat ID.
- [x] **Todoist:** go to Settings → Integrations → Developer and copy the API token.
- [x] **Google Cloud:** create a project, enable the Gmail API, and set up the OAuth consent screen
      (External, add yourself as a user). Create an OAuth client of type *Desktop app* and download
      `credentials.json`. Then **Publish the app → In production**. You'll see an "unverified app"
      warning when you log in; that's fine for personal use.
- [x] **Parley:** save the key in `.env` and the docs in `docs/parley.md`. Confirm the MIT data-risk rule
      allows email content. **Do this before Step 3.**
- [x] Check all keys are stored. Each should print "set":
      `./scripts/set_secret.sh --check TODOIST_TOKEN` (repeat for each key)

### Step 1.5: Quick prototype in Chrome (15 min, optional)
With Gmail open in Chrome, ask Claude in Chrome: *"Read my last 20 primary-inbox emails and list
the to-dos you'd propose using PLAN.md section C. Don't click or send anything."* Note what it gets
right, wrong or misses, and use that to improve the prompt in section C. This tests the idea before
you write any code.

### Step 2: Milestone 1: four "hello worlds" (2 h)
Each client works on its own: print 5 email subjects, list Todoist tasks, Parley says hi,
Telegram sends "hello". **Commit.**
- [x] Gmail prints the 5 newest Primary-inbox subjects (`token.json` created)
- [x] Todoist lists open tasks
- [x] Parley replies to a ping
- [x] Telegram bot sends "hello"

### Step 3: Milestone 2: extraction with fixtures (2 h)
Save about 10 real emails (anonymised) as JSON fixtures, a mix of to-dos and noise. Then iterate
on the extraction prompt in `--dry-run` until the output looks right. This is where quality comes from.
- [x] `run_once.py --dry-run --fixtures` on 15 real emails: bill caught, newsletters/receipts/alerts ignored

### Step 4: Milestone 3: digest + buttons + create tasks (2 h)
**New tasks only.** Send the digest, handle Add/Skip, ask for the deadline after every Add, then
create the task in the Todoist Inbox with the email link. **Commit.**
- [x] Digest sent; Add → deadline (button or typed) → exactly one Inbox task with email link; Skip works
- [x] Bonus: bot commands /checknew (run now), /checkexisting (list open tasks), /help

### Step 5: Milestone 4: memory & dedup (1 h)
SQLite: processed message IDs, proposals, and the last-run timestamp ("since last run").
- [x] `run_once.py` twice in a row: run 1 processes new mail, run 2 finds 0 emails → "Nothing today ✅"
- [x] Duplicate titles dropped (open tasks, proposals from the last 30 days, same batch) via word
      matching; numbers must match exactly; dropped items are listed at the end of the digest

### Step 6: Milestone 5: updates to existing tasks (2 h)
Pass open Todoist tasks to the LLM so it can return `update` with a `task_id`. Add Update/Skip buttons
and show the before → after change in the digest.
- [x] Conservice fixture → correct update (due 16 Oct → 1 Nov); Skip leaves the task unchanged and the
      same update is never proposed again; Update changes only the listed field (tested on a throwaway task)

### Step 7: Milestone 6: run daily (1 h). DEFERRED
JobQueue at 7:30 and catch-up on startup. A `launchd` agent keeps the bot running after login.
Optional: `caffeinate`. Note that the bot only answers taps while your Mac is awake.
**Deferred (16 Nov):** the code was written once (commit ffede71) and then removed, never installed.
We'll do scheduling later, together with hosting, so the bot runs mornings without the laptop.
Until then I start each run by hand (`/checknew` or `scripts/run_once.py`).

### Step 8: Three-morning trial. NOT DONE, folded into the v2 trial (PLAN_V2.md, M6)
Keep a small log (`trial_log.md`): items proposed, real to-dos, approved, landed correctly, minutes
to clear. That's your success evidence for the proseminar.

**If you're behind schedule:** drop Step 6 (updates). New tasks plus dedup still meets most of the
success criteria.

---

## Prompt templates

### A. The general template (use for every build prompt)
```
CONTEXT: [Which milestone / what already works. CLAUDE.md has the project background.]
GOAL: [One concrete thing to build.]
INPUTS/OUTPUTS: [What goes in, what comes out, example if possible.]
CONSTRAINTS: [Files to touch, libraries to use, things NOT to change.]
DONE WHEN: [A command I can run and what I should see.]
Before coding: tell me your plan in 3–5 bullets and ask if anything is unclear.
```
Tips: one milestone per session (use `/clear` between them). Paste exact error messages. Ask
"what did you change and why?" after each step. Commit before every big prompt.

### B. Filled-in prompts per milestone

**Step 1 helper**
```
CONTEXT: Starting Inbox Butler (see CLAUDE.md). Nothing is built yet.
GOAL: Walk me step by step through getting credentials for Telegram (bot token + my chat ID),
Todoist (API token) and Gmail (Google Cloud project, OAuth consent screen, desktop client,
publish to "In production"). Then create a .env.example listing every variable I need.
CONSTRAINTS: Wait for me to confirm each step before the next one. Don't write app code yet.
DONE WHEN: I have a filled .env and credentials.json, and .gitignore protects them.
```

**Milestone 1**
```
CONTEXT: Credentials are in .env and credentials.json. Parley docs are in docs/parley.md.
GOAL: Create gmail_client.py, todoist_client.py, extractor.py (just a ping for now) and a
minimal bot.py, each with a `if __name__ == "__main__"` smoke test.
DONE WHEN: `uv run python -m butler.gmail_client` prints the subjects of my last 5 primary-inbox
emails; todoist_client prints my open tasks; extractor prints a reply from Parley; bot sends
"hello" to my Telegram chat.
Before coding: tell me your plan and which libraries you'll use.
```

**Milestone 2**
```
CONTEXT: All four clients work individually.
GOAL: Implement extractor.extract(emails, open_tasks) -> list of proposals, using Parley with
strict JSON output. Create tests/fixtures/ with a script that saves my last 15 primary emails
(subject, sender, date, snippet, body trimmed to 3000 chars, threadId) so I can anonymise them.
Add scripts/run_once.py --dry-run --fixtures that prints the proposals as a readable table.
CONSTRAINTS: Use the extraction prompt in PLAN.md section C. Validate the JSON; on failure,
retry once, then skip the email and log it.
DONE WHEN: Running on fixtures gives sensible to-dos and ignores newsletters/receipts.
```

**Milestone 3**
```
CONTEXT: Extraction works in --dry-run.
GOAL: Send one Telegram digest: a header with date and count, then one message per proposal
with title, due date, sender/subject, email link, and inline buttons [✅ Add] [⏭ Skip].
On Add: ALWAYS ask for the deadline before creating anything. Edit the same message to
"When is the deadline?" with buttons [<suggested date> (suggested)] (only if the LLM gave one)
[Today] [Tomorrow] [This Fri] [Next Mon] [No date], and also accept a typed reply
(e.g. "next thursday"), passed to Todoist as due_string. Then create the task in the Todoist
Inbox (content = title, due_date or due_string, description = email link + one-line reason)
and edit the message to "Added ✅ (due <date>)". On Skip: edit it to "Skipped".
CONSTRAINTS: New tasks only for now. callback_data is max 64 bytes, so store proposals in SQLite and
put only short codes on buttons ("add:<id>", "skip:<id>", "due:<id>:<choice>"). Add moves the
proposal to status awaiting_date; only picking a date writes to Todoist. A typed reply applies to
the most recent proposal awaiting a date. Tapping any button twice must not create two tasks.
DONE WHEN: `run_once.py` (live) sends the digest; tapping Add then a date (or typing one) creates
exactly one correct task with that deadline.
```

**Milestone 4**
```
GOAL: Make it never propose the same thing twice. Store processed Gmail message IDs and the
last successful run timestamp; fetch only emails since then (first run: 24h). Also skip a
proposal if an open Todoist task or a past proposal has a very similar title (ask the LLM or
use simple normalized matching. Recommend one and explain why).
DONE WHEN: Running run_once.py twice in a row sends "Nothing today ✅" the second time.
```

**Milestone 5**
```
GOAL: Support updates. The extractor receives my open Todoist tasks (id, content, due) and may
return {"action":"update","task_id":..., "changes":{...}, "reason":...} when an email changes an
existing task (e.g. new deadline). The digest shows "Update: <task> — due Fri → Mon" with
[🔄 Update] [⏭ Skip]. On Update, apply only the listed changes.
CONSTRAINTS: If unsure whether it's new or an update, the model must choose "update" only when
confident; otherwise propose "new" and mention the possible match in the reason.
DONE WHEN: A fixture email that moves a deadline produces a correct update proposal.
```

**Milestone 6**
```
GOAL: Make bot.py the single long-running entry point: polling for button taps + JobQueue
running the pipeline every day at 07:30 (America/New_York). On startup, run immediately if the
last successful run was >20h ago. Add a /run command in Telegram to trigger it manually.
Create a launchd plist so it starts at login and restarts if it crashes, with logs in ~/Library/Logs.
DONE WHEN: After reboot + login, the bot is running and /run works from my phone.
```

### C. The extraction prompt (what the agent itself sends to Parley)
```
You are an assistant that finds action items for {MY_NAME} ({MY_EMAIL}) in their email.

An action item is something {MY_NAME} personally needs to do: reply with information, submit,
sign, pay, register, prepare, attend-and-prepare, or follow up. NOT action items: newsletters,
receipts, notifications, FYIs, marketing, things others will do, events with no prep needed,
security/login alerts and sign-in codes (unless they ask for a specific action). Bills with an
amount due ARE action items ("Pay ...").

Today is {TODAY} ({WEEKDAY}). Convert relative dates ("by Friday") to YYYY-MM-DD.

Here are {MY_NAME}'s current open Todoist tasks:
{OPEN_TASKS_JSON}   // [{id, content, due}]

For each email below, decide:
- "new": an action item not covered by any open task
- "update": an email that changes an existing task (deadline, details). Include task_id,
  set "title" to the task's current content, and in "changes" fill only the fields that
  change (leave the others null).
- or nothing.
Never propose something already covered by an open task without changes.
Choose "update" only when you are confident the email is about that exact task. If unsure,
propose "new" and mention the possible matching task in the reason.

Return ONLY JSON:
{"items":[{"action":"new|update","email_id":"...","task_id":null,
"title":"verb-first, ≤ 10 words","due_date":"YYYY-MM-DD or null",
"changes":{"title":null,"due_date":null}, "reason":"≤ 15 words why", "confidence":0.0-1.0}]}

EMAILS:
{EMAILS_JSON}   // [{id, thread_id, from, subject, date, body}]
```

### D. Debugging template
```
WHAT I DID: [command I ran]
WHAT I EXPECTED: [...]
WHAT HAPPENED: [paste the full error / output]
Find the root cause before changing code. Explain it in 2 sentences, then make the smallest fix.
```
