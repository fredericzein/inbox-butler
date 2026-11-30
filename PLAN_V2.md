# Inbox Butler v2: Build Plan

## Summary
v2 turns the to-do bot into a morning assistant. I start a session each morning with `/morning`.
The bot sends a short **brief** (today's Todoist tasks and calendar events, no buttons), then
three **approval sections** in order: **to-dos** (as in v1), **replies** (approved ones become
a Gmail draft in the right thread plus a "Send reply to X" task) and **calendar** (events,
deadlines and RSVPs from email, added to Google Calendar). Each section shows up to 5 items and
ends with a [Next ▶] button. Nothing is written without a tap, and nothing is ever sent.

Source of truth: `InboxButlerV2_ProjectBrief_FredericZein.pdf` (6 Nov). Two exceptions agreed on
16 Nov: v2 stays local (no hosting and no automatic 7:30 schedule, see PLAN.md Step 7), and
"without my laptop" is dropped from the success check.

**Success:** over three mornings, the brief and all three sections arrive in order. At least one
to-do, one reply and one event each land correctly: the task in Todoist, the draft in the right
Gmail thread with its task, and the event on my calendar. No duplicates, no email sent, and about
5 minutes per session.

---

## Decisions (16 Nov)
- **Calendar:** Google Calendar only, primary calendar. Outlook/MIT waits for IS&T approval.
- **Carry-over:** unanswered items come back the next morning marked "↩︎ from <day>" and count
  towards the cap of 5. After 3 days they expire silently (status `expired`).
- **Over the cap:** items beyond the first 5 in a section wait in the database and are shown
  in later sessions (carry-overs go first, then by confidence). The same 3-day expiry applies.
- **Unsent drafts:** the bot never edits or deletes a draft. The "Send reply to X" task stays
  in Todoist until I tick it off. The brief shows "✉️ N drafts waiting to be sent" (open tasks
  starting with "Send reply to").
- **Moving between sections:** a [Next ▶] button at the end of each section. Untapped items stay
  pending and carry over. An empty section shows "nothing ✅" and moves on by itself.
- **Approving an RSVP:** adds the event to my calendar AND creates a task "RSVP to <event>"
  (due on the RSVP deadline if there is one), linked to the email. The bot never answers the
  invitation itself.
- **Privacy:** Telegram shows the sender's name and a one-line summary only, never the email
  subject or body. SQLite stores email/thread IDs, the proposal (title, one-line summary, dates)
  and my decisions. It does NOT store subjects, bodies or draft text.
- **Draft text:** written only when I tap Approve. The bot re-reads the thread from Gmail, makes
  one Parley call, and puts the text straight into the Gmail draft. It is never stored or shown
  in Telegram.
- **Google scopes:** one re-login in M1 adds all three scopes at once, so I log in only once:
  `gmail.readonly` + `gmail.compose` (drafts) + `calendar.events` (read and add events).
  Note: `gmail.compose` technically allows sending, and no Google scope allows drafts without
  it. The "never send" rule is therefore enforced by our code AND an automated test (M1, M5).

## Hard rules (on top of CLAUDE.md)
- No code path may call a Gmail send endpoint (`messages.send`, `drafts.send`), answer an
  invitation, or change/move an existing calendar event. New events are created without
  attendees and with `sendUpdates="none"`, so nobody is notified.
- No editing drafts inside Telegram.
- Don't break v1: after every milestone, the to-do flow (Add → deadline, Update, Skip) still works.
- `--dry-run` never writes to Todoist, Gmail, Calendar, Telegram or SQLite.

---

## Milestones
Each milestone is usable on its own. If time runs out, stop after any of them and the bot still
works. **Commit after each one** (check `git status` first: no secret files listed).

### M1: Morning brief, read-only (2 h). DONE 16 Nov
New Google login with the extra scopes, a calendar client, and a `/morning` command that sends
the brief. The to-do digest from v1 follows it unchanged.
- [x] Back up the v1 login: `cp token.json token.v1-backup.json`. Add `token*.json` to
      `.gitignore` first, so the backup is never committed.
- [x] Google Cloud console: enable the **Google Calendar API** in the same project, and add the
      `gmail.compose` and `calendar.events` scopes to the consent screen.
- [x] `gmail_client.py`: SCOPES gets all three scopes. Delete `token.json` and log in again
      (browser opens once). v1's fetch still works.
- [x] New `butler/calendar_client.py`: `events_on(day)` and `events_between(start, end)`
      (read-only for now). Smoke test prints today's event titles and times.
- [x] `butler/brief.py`: builds the brief text from Todoist (due today, plus a count of overdue
      tasks), Calendar (today's events, sorted) and the count of drafts waiting. HTML-escaped,
      no buttons.
- [x] `/morning` in `bot.py`: brief, then the v1 digest. `/checknew` keeps working as before.
- [x] `tests/test_no_send.py` (first version, with `pytest` as a dev dependency): fails if
      `send(`, `sendUpdates="all"` or event `patch`/`update`/`move` appears anywhere in `butler/`
      or `scripts/`. Moved up from M5 because the send-capable scope arrives here.

**DONE WHEN:** `uv run python -m butler.calendar_client` prints today's events.
`uv run python -m butler.brief` prints the brief. `/morning` in Telegram sends the brief and
then the usual to-do digest. `uv run pytest` passes.

### M2: Sectioned flow with to-dos (2 h). DONE 16 Nov (carry-over tested in pytest; first live check next morning)
Put v1 inside the new structure: session, sections, cap of 5, [Next ▶], carry-over and privacy.
- [x] DB migration (`ALTER TABLE`, existing rows kept): `proposals` gets `section`
      (`todo`/`reply`/`event`, default `todo`) and `shown_on` (date last shown). New status
      `expired`. New table `sessions` (date, current section, Telegram message IDs).
- [x] Session flow in `bot.py`: brief → "1/3 📝 To-dos (n)" → items (max 5) → [Next ▶] →
      "2/3 ✉️ Replies" → … For now the replies and calendar sections just say "coming soon".
- [x] Carry-over: pending/awaiting_date items from earlier sessions are shown first with
      "↩︎ from Mon"; items older than 3 days → `expired`.
- [x] Privacy: to-do messages show sender name + title + one-line reason; the email subject is
      removed from Telegram and no longer stored in new proposals.
- [x] One session at a time: `/morning` while one is running replies "already running".
- [x] `run_once.py --dry-run` prints the brief and the sections in order.

**DONE WHEN:** `/morning` gives brief → to-dos (max 5, with [Next ▶]) → replies → calendar.
Add → deadline, Update and Skip still work exactly as in v1. An item I don't tap comes back the
next morning marked "↩︎", and `run_once.py --dry-run --fixtures` shows the same to-dos as v1
(the Conservice bill, 14 ignored).

### M3: Replies (3 h). DONE 29 Nov
Detect emails that need an answer from me. Approve → a draft in the thread + a "Send reply" task.
- [x] Code filters before the LLM (cheap and predictable): skip if the last message in the thread
      is from me (already answered), if the sender looks automated (`noreply`, `no-reply`,
      `notifications@`…) or if the email has a `List-Unsubscribe` header (mailing list).
- [x] Extraction: one Parley call per email now returns to-dos AND replies (see prompt C2).
      A reply item = `{email_id, to_name, summary (≤ 15 words: what my reply would say), confidence}`.
- [x] Telegram: "✉️ Reply to <name>" / "💬 <summary>" / 🔗 Open thread → [✅ Approve] [⏭ Skip].
- [x] On Approve (claim `pending → approved` first, as in v1):
      1. Re-read the thread from Gmail and write the draft with Parley (prompt C3). The text
         goes straight to Gmail: it is not logged, stored or shown.
      2. `drafts.create` with the right `threadId`. To = Reply-To or From of the message I
         answer. `In-Reply-To` = its `Message-ID`. `References` = its `References` + its
         `Message-ID`. Subject = "Re: " + subject (no double "Re: Re:").
      3. Todoist task "Send reply to <name>", due today, with the thread link in the description.
      4. Edit the message to "Draft saved ✅ · task added". If step 3 fails, the draft stays
         and the message says so. If step 1 or 2 fails, the status goes back to `pending`.
- [x] `butler/gmail_client.py` gets `create_reply_draft(...)` and nothing that sends.
- [x] Fixtures: hand-written `tests/fixtures/synthetic_reply_*.json` (made-up people, safe to
      commit) and 2–3 real ones, anonymised, via `scripts/save_fixtures.py`.

**DONE WHEN:** in `--dry-run --fixtures`, the reply fixtures produce reply items, while
newsletters, receipts and already-answered threads don't. Live test: send myself an email from
another account asking a question, run `/morning`, then tap Approve. In Gmail, the draft sits
**inside that thread** (shown as one conversation) with "Re:" and the right recipient, and
Todoist has "Send reply to <name>" with the link. Nothing was sent. The to-do section still works.

Notes from the live test: replies are never proposed for emails I sent myself (my Gmail address
or my own name, e.g. from my MIT account). A draft made through the API can take a while to
appear in the Outlook app (its Gmail sync is slow); Gmail web and iPhone Mail show it at once.

### M4: Calendar (3 h). DONE 29 Nov
Suggest events, deadlines and RSVPs from email. Skip ones already on the calendar and flag conflicts.
- [x] Extraction adds calendar items (prompt C2): `{kind: event|deadline|rsvp, title, date,
      start_time, end_time (or null = all-day), location, rsvp_by, summary, confidence}`.
      A deadline that is also a to-do stays in the to-dos only: the calendar section only gets
      dates to remember with no action of their own (e.g. "Add/drop date").
- [x] Already on the calendar? Look at my events that day: same day + similar title
      (`dedup.is_same`) → dropped and listed as "already on calendar". Gmail often adds
      invitations to the calendar by itself, so this case is common.
- [x] Conflicts: any existing timed event overlapping it → "⚠️ Conflicts with <title> 14:00–15:00".
      This is shown as a warning only; I still decide.
- [x] Telegram: "📅 <title>" / "🗓 Thu 20 Nov, 18:00–19:30 · <location>" / ⚠️ conflict /
      🔗 Open email → [✅ Add to calendar] [⏭ Skip].
- [x] On Approve: `events.insert` on the primary calendar (no attendees, `sendUpdates="none"`,
      email link in the description). For `rsvp`, also the task "RSVP to <title>" (due `rsvp_by`).
      Edit the message to "Added to calendar ✅".

**DONE WHEN:** in `--dry-run --fixtures`, a synthetic invitation becomes an event, a synthetic
"RSVP by Friday" becomes an rsvp, and an event already on my calendar is dropped. Live: approving
one puts it on Google Calendar at the right time (America/New_York), and the RSVP adds its task.
A deliberately overlapping event shows the ⚠️ conflict line.

Notes from testing: prompt rules added (only fixed dates become events; "answer the email" is a
reply, not a to-do; a personal "are you in?" is a reply, formal invitations are RSVPs). Known
noise for M5: a registration deadline can show up both as an event and inside a reply.

### M5: Cross-section dedup and the no-send test (1.5 h). DONE 29 Nov
- [x] "Never propose the same item twice" across all sections, in `dedup.py`:
      - the same email can't produce the same kind of item twice (`email_id` + `section`
        remembered in SQLite, any status, 30 days),
      - replies: one per thread unless a newer message arrives in that thread,
      - events: same date + similar title as any past event proposal,
      - to-do vs event: a to-do and a deadline for the same thing → keep the to-do only.
- [x] Full `tests/test_no_send.py`:
      - a code scan of `butler/` and `scripts/`,
      - a run of the reply and calendar approve functions with a fake Google service that fails
        the test if any `send`, `patch`, `update`, `move` or attendee field is used.
- [x] Port v1's 9 dedup examples into `tests/test_dedup.py`, plus new cross-section cases.

**DONE WHEN:** `uv run pytest` passes. Adding a line like `service.users().drafts().send(...)`
anywhere makes the test FAIL (try it, then undo it). Running `/morning` twice in a row: the second
session shows no new items in any section.

Notes: Gmail fetch now retries on rate limits, reads every page (up to 300 emails) and skips the
thread check for mailing lists (the first catch-up after 13 days hit Google's per-minute quota and
showed v1 only ever read 100 emails). The 16–27 Nov backlog was skipped on purpose (my choice).
Still shown twice sometimes: a reply plus a regular event from the same email (one Skip tap).

### M7: Follow-ups on sent emails (2 h). DONE 30 Nov (code + tests; live task pending). Pulled forward from the nice-to-haves (30 Nov, my call)
A 4th section, **🔔 Follow-ups**, after Calendar, so the trial covers all four sections.
- [x] Find candidates (code, read-only, `butler/followups.py`): emails I sent 3–14 days ago
      where the newest message in the thread is still mine. Skip threads sent only to myself or
      to automated addresses (no-reply, notifications…). At most 15 threads checked per session.
- [x] One Parley call per candidate (prompt C4): does my last message expect an answer? Returns
      the person's name and a one-line "what I'm waiting for". "Thanks!" / "Sounds good" → no.
      A "no" is remembered (message ID only), so the same email is never asked about twice.
- [x] Card: "Follow up with <name> · you wrote on <day>, no answer yet" + the one-liner.
      [✅ Add task] → Todoist task "Follow up with <name>" (link, due today). [⏭ Skip].
      Before adding, Gmail is checked again: if they answered meanwhile, no task.
- [x] Never twice: one follow-up per sent message (`email_id` + section rule), and none if an
      open Todoist task already matches "Follow up with <name>".
- [x] No draft, nothing sent: the nudge itself I write in Gmail. Covered by `test_no_send.py`.

**DONE WHEN:** `uv run pytest` passes (candidates, "no" remembered, cap, session order 1/4…4/4,
approve path with the strict fake Google). Live `--dry-run` lists the follow-ups it would show
and changes nothing. One real follow-up becomes a Todoist task with the thread link.

Notes from testing: 109 tests pass. Live, my Gmail Sent folder is empty since 24 Sep (I write
from my MIT account), so today it finds nothing. Replayed "as if 28 Sep" (read-only): it proposed
one real unanswered email and dropped the threads where the other person had answered. So
follow-ups only become useful here once the MIT inbox is connected (nice-to-have, waits on IS&T),
or for emails I send from Gmail. Still to see live: a real card → Add task → Todoist task.

### M6: Three-morning trial (3 mornings × 10 min)
Each morning: `/morning` and clear all three sections. Then ask Claude to "fill in today's log":
it runs `uv run python scripts/trial_report.py --write N` (read-only checks of Todoist,
Gmail drafts, Calendar and Sent) and asks me only what it can't measure (useful? missed?). Log it in `trial_log_v2.md`: items per section, approved, landed correctly, duplicates,
emails sent (must be 0), minutes per session. This also covers v1's unfinished Step 8.
- [ ] Morning 1
- [ ] Morning 2
- [ ] Morning 3

**DONE WHEN:** across the three mornings: ≥1 to-do, ≥1 reply (draft in the right thread + its
task) and ≥1 event land correctly; 0 duplicates; 0 emails sent; about 5 minutes per session.

**If you're behind schedule:** stop after M3 (to-dos + replies is the biggest win), and do M5's
no-send test anyway (it's short). Calendar (M4) is cut next. Nice-to-haves (MIT inbox, follow-ups
on sent emails, hosting + 7:30 schedule) only after M6 passes.

---

## Prompt templates
Same general template as PLAN.md section A. One milestone per session (`/clear` in between).

### B. Filled-in prompts per milestone

**M1**
```
CONTEXT: v1 works (PLAN.md Steps 0–6). PLAN_V2.md M1. I backed up token.json and enabled the
Calendar API and the two new scopes in the Google Cloud console.
GOAL: calendar_client.py (read-only), brief.py, the /morning command (brief + the v1 digest),
the three scopes in gmail_client.py, and tests/test_no_send.py.
CONSTRAINTS: Don't change the to-do flow. Walk me through the re-login step by step.
DONE WHEN: see PLAN_V2.md M1.
Before coding: tell me your plan in 3–5 bullets.
```

**M2**
```
CONTEXT: M1 done: /morning sends the brief and the v1 digest.
GOAL: The sectioned session from PLAN_V2.md M2: sections with a cap of 5 and [Next ▶],
carry-over with 3-day expiry, DB migration that keeps my existing rows, subject removed from Telegram.
CONSTRAINTS: Add/Skip/Update/deadline behave exactly as in v1. callback_data stays ≤ 64 bytes
(e.g. "next:<session_id>").
DONE WHEN: see PLAN_V2.md M2.
```

**M3**
```
CONTEXT: M2 done: the session has three sections; replies and calendar say "coming soon".
GOAL: The replies section from PLAN_V2.md M3: code filters, extraction prompt C2 (to-dos +
replies), Approve → draft in the thread (prompt C3) + "Send reply to <name>" task.
CONSTRAINTS: No send endpoint anywhere. Draft text never logged, stored or shown in Telegram.
Test the prompt on fixtures in --dry-run before going live.
DONE WHEN: see PLAN_V2.md M3.
```

**M4**
```
CONTEXT: M3 done: replies work.
GOAL: The calendar section from PLAN_V2.md M4: events, deadlines and RSVPs, already-on-calendar
check, conflict warning, Approve → events.insert (+ RSVP task).
CONSTRAINTS: No attendees, sendUpdates="none", never patch/update/move an existing event.
Times in America/New_York. Test on fixtures in --dry-run first.
DONE WHEN: see PLAN_V2.md M4.
```

**M5**
```
CONTEXT: M4 done: all three sections work.
GOAL: Cross-section dedup and the full no-send test from PLAN_V2.md M5, plus v1's dedup
examples as pytest tests.
DONE WHEN: see PLAN_V2.md M5.
```

### C2. The extraction prompt, v2 (extends PLAN.md section C)
Same text as section C for to-dos (kept verbatim, it was tuned on my real emails), plus:
```
Also decide, for the same email:

REPLIES: does this email need a written answer from {MY_NAME} personally? Yes for a direct
question, a request for information or a decision, or a scheduling question addressed to
{MY_NAME}. No for newsletters, notifications, receipts, mass emails, FYIs, threads where
{MY_NAME} is only CC'd, or anything already handled by a to-do above (e.g. "fill in the form").
For each: {"email_id", "to_name": sender's first name, "summary": what the reply would say,
≤ 15 words, e.g. "Confirm Thursday 3pm works and ask for the room", "confidence"}.

CALENDAR: dates {MY_NAME} would want on their calendar:
- "event": a meeting, talk, class change or social event with a date (and time if given),
- "rsvp": an invitation that asks for a response, with the deadline if given,
- "deadline": an important date with NO action of its own (actions are to-dos above).
Skip events {MY_NAME} is clearly not invited to and promotional events.
For each: {"kind", "title" (≤ 8 words), "date": YYYY-MM-DD, "start_time"/"end_time": HH:MM
or null (all-day), "location" or null, "rsvp_by": YYYY-MM-DD or null, "summary" ≤ 15 words,
"confidence"}.

Return ONLY JSON: {"todos":[...as before...], "replies":[...], "events":[...]}
```

### C3. The reply-drafting prompt (only called after I tap Approve)
```
Write a short reply email from {MY_NAME} to {TO_NAME}. It should do this: {SUMMARY}.
Use the thread below for context. Match the tone of the thread (formal if they are formal).
Keep it under 120 words. No subject line, no placeholders like [date]: if a fact is missing,
write the reply so {MY_NAME} can fill it in when editing. Sign off with "{MY_FIRST_NAME}".
Return ONLY JSON: {"body": "..."}

THREAD (oldest first):
{THREAD_JSON}   // [{from, date, body}] trimmed to the last 3 messages
```

### C4. The follow-up prompt (M7, one call per candidate thread)
Code first keeps only threads where my message is the newest, 3–14 days old, to a real person.
Parley then sees the newest 3 messages (from, to, date, body) and answers
`{"needs_followup", "to_name", "summary", "confidence"}`. YES only if my last message expects an
answer or action (question, request, proposal awaiting yes/no). NO for thanks, "sounds good",
confirmations, FYIs, closing answers, automated systems, group announcements. Below 0.6 = no.
Full text: `butler/followups.py` (PROMPT).
