"""Telegram bot: the morning session (brief → to-dos → replies → calendar → follow-ups) and its buttons.

Send a session:    uv run python scripts/run_once.py            (see that file)
Listen for taps:   uv run python -m butler.bot                  (Ctrl+C to stop)

Commands in the chat (only answered for TELEGRAM_CHAT_ID):
  /morning        brief of today (tasks + calendar), then the sections, each with [Next ▶]
  /checknew       the same session without the brief
  /checkexisting  list my open Todoist tasks (read-only)
  /help           list the commands

Taps made while the listener isn't running are kept by Telegram and handled when it starts.
Nothing is written to Todoist until you tap Add AND pick (or type) a deadline,
or tap Update on an update proposal (that one applies straight away: the change IS the date).
"""

import asyncio
import html
import logging
import os
from datetime import date, datetime, timedelta

import requests
from dotenv import load_dotenv
from telegram import Bot, BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import TelegramError
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler, ContextTypes,
                          MessageHandler, filters)

from butler import brief, calendar_client, db, followups, gmail_client, pipeline, replies, todoist_client
from butler.extractor import sender_name
from butler.google_auth import LoginNeeded

log = logging.getLogger(__name__)

# Only one session can be starting at a time (e.g. /checknew tapped during /morning).
_session_lock = asyncio.Lock()


def _chat_id():
    load_dotenv()
    return int(os.environ["TELEGRAM_CHAT_ID"])


# ---------- Formatting ----------

def _pretty(d):
    """'2026-11-01' -> 'Sun 1 Nov'."""
    return date.fromisoformat(d).strftime("%a %-d %b")


def _due_or_none(d):
    return _pretty(d) if d else "no date"


def render_proposal(p):
    """The text of one proposal message. HTML mode, so every email field is escaped.

    Privacy: only the sender's name, the title and the one-line reason. Never the subject or body.
    """
    e = html.escape
    head = ""
    if p.get("created_at") and db.is_carry_over(p, date.today()):
        head = f"↩︎ <i>from {_pretty(p['created_at'][:10])}</i>\n"
    if p["action"] == "event":
        label = {"event": "📅", "rsvp": "📨 RSVP:", "deadline": "⏰ Deadline:"}[p["kind"]]
        when = _pretty(p["date"])
        if p.get("start_time"):
            when += f", {p['start_time']}–{p['end_time']}"
        head += f"{label} <b>{e(p['title'])}</b>\n🗓 {when}"
        head += f" · {e(p['location'])}\n" if p.get("location") else "\n"
        if p.get("rsvp_by"):
            head += f"📨 RSVP by {_pretty(p['rsvp_by'])}\n"
        for c in p.get("conflicts", []):
            head += f"⚠️ Conflicts with {e(c)}\n"
        return (
            head +
            f"✉️ {e(p['email_from'])}\n"
            f"💬 {e(p['reason'])}\n"
            f'🔗 <a href="{e(p["email_link"])}">Open email</a>'
        )
    if p["action"] == "followup":
        return (
            head +
            f"🔔 <b>Follow up with {e(p['to_name'])}</b>\n"
            f"🕒 You wrote on {_pretty(p['sent_on'])}, no answer yet\n"
            f"💬 Waiting for {e(p['reason'])}\n"
            f'🔗 <a href="{e(p["email_link"])}">Open thread</a>'
        )
    if p["action"] == "reply":
        return (
            head +
            f"✉️ <b>Reply to {e(p['email_from'])}</b>\n"
            f"💬 {e(p['reason'])}\n"
            f'🔗 <a href="{e(p["email_link"])}">Open thread</a>'
        )
    if p["action"] == "update":
        before, changes = p["before"], p["changes"]
        head += f"🔄 <b>Update:</b> {e(before['title'])}\n"
        if "title" in changes:
            head += f"✏️ Title: {e(before['title'])} → <b>{e(changes['title'])}</b>\n"
        if "due_date" in changes:
            head += f"📅 Due: {_due_or_none(before['due_date'])} → <b>{_pretty(changes['due_date'])}</b>\n"
    else:
        due = f"{_pretty(p['due_date'])} (suggested)" if p.get("due_date") else "none suggested"
        head += f"📝 <b>{e(p['title'])}</b>\n📅 Due: {due}\n"
    return (
        head +
        f"✉️ {e(sender_name(p['email_from']))}\n"  # old v1 rows still hold "Name <address>"
        f"💬 {e(p['reason'])}\n"
        f'🔗 <a href="{e(p["email_link"])}">Open email</a>'
    )


def first_keyboard(p, pid):
    """[✅ Add] for new tasks, [🔄 Update] for updates, [✅ Approve] for replies; each with [⏭ Skip]."""
    first = {
        "update": InlineKeyboardButton("🔄 Update", callback_data=f"upd:{pid}"),
        "reply": InlineKeyboardButton("✅ Approve", callback_data=f"rep:{pid}"),
        "event": InlineKeyboardButton("✅ Add to calendar", callback_data=f"cal:{pid}"),
        "followup": InlineKeyboardButton("✅ Add task", callback_data=f"fol:{pid}"),
    }.get(p["action"], InlineKeyboardButton("✅ Add", callback_data=f"add:{pid}"))
    return InlineKeyboardMarkup([[first, InlineKeyboardButton("⏭ Skip", callback_data=f"skip:{pid}")]])


def due_choices(today, suggested=None):
    """The deadline buttons as (code, label, ISO date or None). Dates are worked out at tap time."""
    this_fri = today + timedelta(days=(4 - today.weekday()) % 7)      # today if it's Friday
    next_mon = today + timedelta(days=(0 - today.weekday()) % 7 or 7)  # never today
    choices = []
    if suggested:
        choices.append(("sug", f"⭐ {_pretty(suggested)} (suggested)", suggested))
    choices += [
        ("today", "Today", today.isoformat()),
        ("tom", "Tomorrow", (today + timedelta(days=1)).isoformat()),
        ("fri", f"This Fri ({this_fri.strftime('%-d %b')})", this_fri.isoformat()),
        ("mon", f"Next Mon ({next_mon.strftime('%-d %b')})", next_mon.isoformat()),
        ("none", "No date", None),
    ]
    return choices


def date_keyboard(p):
    buttons = [InlineKeyboardButton(label, callback_data=f"due:{p['id']}:{code}")
               for code, label, _ in due_choices(date.today(), p.get("due_date"))]
    rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]  # two buttons per row
    rows.append([InlineKeyboardButton("⏭ Skip", callback_data=f"skip:{p['id']}")])
    return InlineKeyboardMarkup(rows)


def render_duplicates(duplicates):
    lines = [f"• <i>{html.escape(p['title'])}</i> ≈ {html.escape(match)}" for p, match in duplicates]
    return "🔁 <b>Skipped as duplicate</b> (already there or proposed recently):\n" + "\n".join(lines)


# ---------- The morning session: brief → to-dos → replies → calendar → follow-ups ----------

# The sections in session order: (key stored in the database, title shown in Telegram).
SECTIONS = [("todo", "📝 To-dos"), ("reply", "✉️ Replies"), ("event", "📅 Calendar"),
            ("followup", "🔔 Follow-ups")]
CAP = 5  # max items shown per section per session; the rest wait for the next session
COMING_SOON = {}  # sections not built yet, shown as "coming soon" (none left since M7)
SECTION_KEYS = [key for key, _ in SECTIONS]
SECTION_OF_ACTION = db.SECTION_OF_ACTION


async def send_session(proposals, duplicates=(), bot=None, with_brief=False, kind="script",
                       started_at=None):
    """Start a session: (brief), save the new proposals, then show sections in order.

    Pass `bot` when already inside the running bot; scripts leave it out.
    """
    if bot is None:
        load_dotenv()
        async with Bot(os.environ["TELEGRAM_BOT_TOKEN"]) as bot:
            return await send_session(proposals, duplicates, bot, with_brief, kind, started_at)

    today = date.today()
    if with_brief:
        await send_brief(bot)
    expired, reset = db.tidy_open_items(today)
    if expired or reset:
        log.info("session: %d item(s) expired, %d date question(s) reset", expired, reset)
    for p in proposals:
        if p["action"] == "reply":
            # One reply card per thread: a newer email replaces an older unanswered card.
            for old in db.supersede_replies(p["thread_id"]):
                await _retire_old_message(bot, old, "↩︎ Replaced by a newer email in this thread")
        # All saved; the cap only limits what's SHOWN.
        db.add_proposal(p, section=SECTION_OF_ACTION[p["action"]])
    session_id = db.create_session(today, SECTION_KEYS[0], kind, started_at)
    await show_sections_from(bot, session_id, 0, duplicates)


async def send_brief(bot):
    text = await asyncio.to_thread(brief.build_brief)
    await bot.send_message(_chat_id(), text, parse_mode=ParseMode.HTML, disable_web_page_preview=True)


async def show_sections_from(bot, session_id, index, duplicates=()):
    """Send sections from `index` on. Stops at the first one that shows items (it ends with
    [Next ▶] and waits for me); empty sections move on by themselves."""
    while index < len(SECTIONS):
        if await send_section(bot, session_id, index, duplicates):
            return
        db.move_session(session_id, SECTION_KEYS[index], _after(SECTION_KEYS[index]))
        index += 1
    await bot.send_message(_chat_id(), "✅ <b>That's all for today.</b>", parse_mode=ParseMode.HTML)


def _after(key):
    """The section after `key`, or 'done' after the last one."""
    i = SECTION_KEYS.index(key)
    return SECTION_KEYS[i + 1] if i + 1 < len(SECTION_KEYS) else "done"


async def send_section(bot, session_id, index, duplicates=()):
    """Send one section. Returns True if it shows items (and so waits for [Next ▶])."""
    key, title = SECTIONS[index]
    chat_id, today = _chat_id(), date.today()
    header = f"<b>{index + 1}/{len(SECTIONS)} {title}</b>"
    mine = [(p, m) for p, m in duplicates if SECTION_OF_ACTION[p["action"]] == key]
    dup_note = ("\n\n" + render_duplicates(mine)) if mine else ""  # each section lists its own

    if key in COMING_SOON:
        await bot.send_message(chat_id, f"{header} · <i>{COMING_SOON[key]}</i>", parse_mode=ParseMode.HTML)
        return False

    items = db.open_items(key, today)
    shown, waiting = items[:CAP], len(items) - CAP
    if not shown:
        await bot.send_message(chat_id, f"{header} · nothing new ✅{dup_note}", parse_mode=ParseMode.HTML)
        return False

    more = f" · {waiting} more next time" if waiting > 0 else ""
    await bot.send_message(chat_id, f"{header} · {len(shown)}{more}", parse_mode=ParseMode.HTML)
    for p in shown:
        await _retire_old_message(bot, p)
        msg = await bot.send_message(chat_id, render_proposal(p), parse_mode=ParseMode.HTML,
                                     reply_markup=first_keyboard(p, p["id"]),
                                     disable_web_page_preview=True)
        db.mark_shown(p["id"], msg.message_id, today, session_id)
    if dup_note:
        await bot.send_message(chat_id, dup_note.strip(), parse_mode=ParseMode.HTML)

    following = _after(key)
    label = "Finish ✅" if following == "done" else f"Next ▶ {dict(SECTIONS)[following]}"
    await bot.send_message(
        chat_id, "Done here? Anything you don't tap comes back next time.",
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(
            label, callback_data=f"next:{session_id}:{key}")]]),
    )
    return True


async def _retire_old_message(bot, p, note="↩︎ Moved to a newer session"):
    """Take the buttons off a proposal's old message (it was re-sent, or replaced),
    so only one message per item can be tapped."""
    if not p.get("message_id"):
        return
    try:
        await bot.edit_message_text(
            chat_id=_chat_id(), message_id=p["message_id"],
            text=f"{render_proposal(p)}\n\n<i>{note}</i>",
            parse_mode=ParseMode.HTML, disable_web_page_preview=True,
        )
    except TelegramError as e:  # e.g. I deleted the old message: nothing to retire
        log.info("proposal %s: old message not edited (%s)", p["id"], e)


async def on_next(query, bot, session_id, from_key):
    """[Next ▶] tapped: move the session on (only once) and send the following sections."""
    if from_key not in SECTION_KEYS or not db.move_session(session_id, from_key, _after(from_key)):
        return  # double tap, or a button from an older point in the session
    await query.edit_message_text(f"✔️ {dict(SECTIONS)[from_key]} done")
    await show_sections_from(bot, session_id, SECTION_KEYS.index(from_key) + 1)


# ---------- Handling taps and typed dates ----------

async def _edit(bot, p, footer, keyboard=None):
    """Re-draw a proposal's message with a status line underneath."""
    await bot.edit_message_text(
        chat_id=_chat_id(), message_id=p["message_id"],
        text=f"{render_proposal(p)}\n\n{footer}", parse_mode=ParseMode.HTML,
        reply_markup=keyboard, disable_web_page_preview=True,
    )


async def create_task(bot, p, due_date=None, due_string=None):
    """Create the Todoist task for an awaiting_date proposal. Returns a status text for the user."""
    # Claim it first: if this was a double tap, the second one stops here.
    if not db.move_status(p["id"], ["awaiting_date"], "approved"):
        return None
    try:
        task = await asyncio.to_thread(
            todoist_client.create_task,
            content=p["title"],
            description=f"{p['reason']}\n\n📧 {p['email_link']}",
            due_date=due_date, due_string=due_string,
        )
    except requests.HTTPError as e:
        # Undo the claim so you can try another date.
        db.move_status(p["id"], ["approved"], "awaiting_date")
        log.warning("proposal %s: Todoist refused the task (%s)", p["id"], e.response.status_code)
        return "⚠️ Todoist didn't accept that. Tap a date or type another one."

    db.set_todoist_task_id(p["id"], task["id"])
    due = (task.get("due") or {}).get("date")
    footer = f"<b>Added ✅</b> (due {_pretty(due[:10])})" if due else "<b>Added ✅</b> (no date)"
    await _edit(bot, p, footer)
    return footer


async def apply_update(bot, p):
    """Apply an update proposal's changes to its Todoist task (only the listed fields)."""
    if not db.move_status(p["id"], ["pending"], "approved"):
        return  # double tap, or already skipped
    try:
        await asyncio.to_thread(
            todoist_client.update_task, p["task_id"],
            title=p["changes"].get("title"), due_date=p["changes"].get("due_date"),
        )
    except requests.HTTPError as e:
        db.move_status(p["id"], ["approved"], "pending")
        log.warning("proposal %s: Todoist refused the update (%s)", p["id"], e.response.status_code)
        hint = "The task no longer exists." if e.response.status_code == 404 else "Try again in a moment."
        await _edit(bot, p, f"⚠️ Couldn't update. {hint}", first_keyboard(p, p["id"]))
        return
    db.set_todoist_task_id(p["id"], p["task_id"])
    await _edit(bot, p, "<b>Updated 🔄</b>")


async def approve_reply(bot, p):
    """Approve on a reply: Gmail draft in the thread, then a "Send reply to X" task.

    Nothing is sent: the draft waits in Gmail for me to edit and send it myself.
    """
    if not db.move_status(p["id"], ["pending"], "approved"):
        return  # double tap, or already skipped
    await _edit(bot, p, "⏳ <i>Writing the draft…</i>")
    try:
        draft_id = await asyncio.to_thread(replies.draft_reply, p)
    except replies.AlreadyAnswered:
        db.move_status(p["id"], ["approved"], "skipped")
        await _edit(bot, p, "<b>Already answered in Gmail</b> · no draft needed")
        return
    except Exception as e:
        # No draft was saved: put it back so I can try again (or skip).
        db.move_status(p["id"], ["approved"], "pending")
        log.warning("proposal %s: draft failed (%s)", p["id"], type(e).__name__)
        await _edit(bot, p, "⚠️ Couldn't save the draft. Try again in a moment.", first_keyboard(p, p["id"]))
        return
    db.set_result_id(p["id"], "draft_id", draft_id)

    try:
        task = await asyncio.to_thread(
            todoist_client.create_task,
            content=f"{brief.SEND_REPLY_PREFIX} {p['to_name']}",
            description=f"Draft saved in Gmail: edit and send it from the thread.\n\n📧 {p['email_link']}",
            due_date=date.today().isoformat(),
        )
    except requests.HTTPError as e:
        log.warning("proposal %s: draft saved, Todoist refused the task (%s)", p["id"], e.response.status_code)
        await _edit(bot, p, "<b>Draft saved ✅</b> · ⚠️ the Todoist task couldn't be added")
        return
    db.set_todoist_task_id(p["id"], task["id"])
    await _edit(bot, p, "<b>Draft saved ✅</b> in the thread · task added: "
                        f"<i>{html.escape(brief.SEND_REPLY_PREFIX)} {html.escape(p['to_name'])}</i>")


async def approve_event(bot, p):
    """Add to calendar: insert the event (no guests, no notifications). For an RSVP, also add
    an "RSVP to X" task: the bot never answers the invitation itself."""
    if not db.move_status(p["id"], ["pending"], "approved"):
        return  # double tap, or already skipped
    try:
        event_id = await asyncio.to_thread(calendar_client.add_event, p)
    except Exception as e:
        db.move_status(p["id"], ["approved"], "pending")
        log.warning("proposal %s: calendar insert failed (%s)", p["id"], type(e).__name__)
        await _edit(bot, p, "⚠️ Couldn't add it to the calendar. Try again in a moment.",
                    first_keyboard(p, p["id"]))
        return
    db.set_result_id(p["id"], "calendar_event_id", event_id)
    if p["kind"] != "rsvp":
        await _edit(bot, p, "<b>Added to calendar ✅</b>")
        return
    title = f"RSVP to {p['title']}"
    try:
        task = await asyncio.to_thread(
            todoist_client.create_task, content=title,
            description=f"{p['reason']}\n\n📧 {p['email_link']}",
            due_date=p.get("rsvp_by") or p["date"],
        )
    except requests.HTTPError as e:
        log.warning("proposal %s: event added, Todoist refused the RSVP task (%s)", p["id"], e.response.status_code)
        await _edit(bot, p, "<b>Added to calendar ✅</b> · ⚠️ the RSVP task couldn't be added")
        return
    db.set_todoist_task_id(p["id"], task["id"])
    await _edit(bot, p, f"<b>Added to calendar ✅</b> · task added: <i>{html.escape(title)}</i>")


async def approve_followup(bot, p):
    """Add task on a follow-up: a Todoist task "Follow up with X", due today.

    First a read-only look at the thread: if they answered meanwhile, no task is needed.
    Nothing is drafted or sent: I write the nudge myself in Gmail.
    """
    if not db.move_status(p["id"], ["pending"], "approved"):
        return  # double tap, or already skipped
    try:
        waiting = await asyncio.to_thread(followups.still_waiting, gmail_client.get_service(), p["thread_id"])
    except Exception as e:  # can't look: add the task anyway, it's harmless
        log.warning("proposal %s: couldn't re-check the thread (%s)", p["id"], type(e).__name__)
        waiting = True
    if not waiting:
        db.move_status(p["id"], ["approved"], "skipped")
        await _edit(bot, p, "<b>They already answered ✅</b> · no task needed")
        return
    try:
        task = await asyncio.to_thread(
            todoist_client.create_task, content=p["title"],
            description=f"Waiting for {p['reason']} (you wrote on {p['sent_on']}).\n\n📧 {p['email_link']}",
            due_date=date.today().isoformat(),
        )
    except requests.HTTPError as e:
        db.move_status(p["id"], ["approved"], "pending")
        log.warning("proposal %s: Todoist refused the follow-up task (%s)", p["id"], e.response.status_code)
        await _edit(bot, p, "⚠️ Todoist didn't accept that. Try again in a moment.", first_keyboard(p, p["id"]))
        return
    db.set_todoist_task_id(p["id"], task["id"])
    await _edit(bot, p, f"<b>Task added ✅</b> <i>{html.escape(p['title'])}</i> (due today)")


async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()  # stops the loading spinner on the button
    if update.effective_chat.id != _chat_id():
        return
    kind, first, *rest = query.data.split(":")
    if kind == "next":  # next:<session_id>:<section>
        if rest:
            await on_next(query, context.bot, int(first), rest[0])
        return
    p = db.get_proposal(int(first))
    if p is None:
        return

    if kind == "skip":
        if db.move_status(p["id"], ["pending", "awaiting_date"], "skipped"):
            await _edit(context.bot, p, "<b>Skipped ⏭</b>")
    elif kind == "upd" and p["action"] == "update":
        await apply_update(context.bot, p)
    elif kind == "rep" and p["action"] == "reply":
        await approve_reply(context.bot, p)
    elif kind == "cal" and p["action"] == "event":
        await approve_event(context.bot, p)
    elif kind == "fol" and p["action"] == "followup":
        await approve_followup(context.bot, p)
    elif kind == "add":
        if db.move_status(p["id"], ["pending"], "awaiting_date"):
            await _edit(context.bot, p, "<b>When is the deadline?</b>\nTap one, or type a date "
                                        "(e.g. <i>next thursday</i>).", date_keyboard(p))
    elif kind == "due":
        choices = {code: d for code, _, d in due_choices(date.today(), p.get("due_date"))}
        if rest and rest[0] in choices:
            footer = await create_task(context.bot, p, due_date=choices[rest[0]])
            if footer and footer.startswith("⚠️"):
                await context.bot.send_message(_chat_id(), footer)


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """A typed message is a deadline for the most recent proposal waiting for one."""
    p = db.latest_awaiting_date()
    if p is None:
        await update.message.reply_text("Nothing is waiting for a deadline right now.")
        return
    footer = await create_task(context.bot, p, due_string=update.message.text.strip())
    if footer:
        await update.message.reply_html(f"{html.escape(p['title'])}: {footer}")


# ---------- Commands ----------

COMMANDS = [
    ("morning", "Morning session: brief, then to-dos, replies, calendar, follow-ups"),
    ("checknew", "Same session without the brief (check new email now)"),
    ("checkexisting", "List my open Todoist tasks"),
    ("help", "What can this bot do?"),
]


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    lines = [f"/{name}: {desc}" for name, desc in COMMANDS]
    await update.message.reply_text("📬 Inbox Butler\n\n" + "\n".join(lines))


async def run_session(update: Update, context: ContextTypes.DEFAULT_TYPE, with_brief):
    """fetch → extract → dedup → session → remember. Shared by /morning and /checknew.

    If reading new email fails, the session still runs with the items carried over,
    but the run isn't recorded, so the next session looks at those emails again.
    """
    if _session_lock.locked():
        await update.message.reply_text("⏳ A session is already starting, it's on its way.")
        return
    requested_at = datetime.now()  # the session's start, for the trial report
    kind = "morning" if with_brief else "checknew"
    async with _session_lock:
        if with_brief:
            await send_brief(context.bot)
        await update.message.reply_text("🔎 Checking new email since the last run… (about a minute)")
        started_at = datetime.now()
        try:
            # Gmail, Todoist and Parley calls are slow and not async: run them in a worker
            # thread so the bot keeps answering button taps meanwhile.
            emails = await asyncio.to_thread(pipeline.fetch_emails)
            proposals, skipped, duplicates = await asyncio.to_thread(
                pipeline.find_proposals, emails, with_followups=True)
        except LoginNeeded as e:
            log.warning("session: %s", e)
            await update.message.reply_text("⚠️ Google login needed. On the Mac, run:\n"
                                            "uv run python -m butler.google_auth\n"
                                            "Showing earlier items only.")
            emails = None
        except Exception:
            log.exception("session: reading new email failed")
            await update.message.reply_text("⚠️ Couldn't check new email (see the bot's terminal). "
                                            "Showing earlier items only.")
            emails = None
        if emails is None:
            await send_session([], bot=context.bot, kind=kind, started_at=requested_at)
            return
        await send_session(proposals, duplicates, bot=context.bot, kind=kind, started_at=requested_at)
        pipeline.record_success(started_at, emails, proposals, skipped)
        if skipped:
            await update.message.reply_text(f"⚠️ {len(skipped)} email(s) couldn't be processed and were skipped.")


async def cmd_morning(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await run_session(update, context, with_brief=True)


async def cmd_checknew(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await run_session(update, context, with_brief=False)


async def cmd_checkexisting(update: Update, context: ContextTypes.DEFAULT_TYPE):
    tasks = await asyncio.to_thread(todoist_client.list_open_tasks)
    if not tasks:
        await update.message.reply_text("No open tasks in Todoist 🎉")
        return
    today = date.today().isoformat()

    def due_of(t):
        return ((t.get("due") or {}).get("date") or "")[:10]  # "" = no date

    # Tasks with a date first (soonest on top), then the ones without.
    tasks.sort(key=lambda t: (due_of(t) == "", due_of(t)))
    lines = []
    for t in tasks:
        d = due_of(t)
        when = "" if not d else f" · {_pretty(d)}" + (" ⚠️ overdue" if d < today else "")
        lines.append(f"• {html.escape(t['content'])}<i>{when}</i>")

    # Telegram messages max out at 4096 characters, so send long lists in pieces.
    chunk = f"📋 <b>{len(tasks)} open tasks</b>\n"
    for line in lines:
        if len(chunk) + len(line) > 4000:
            await update.message.reply_html(chunk)
            chunk = ""
        chunk += line + "\n"
    await update.message.reply_html(chunk)


async def _register_commands(app):
    """Show the commands in Telegram's "/" menu."""
    await app.bot.set_my_commands([BotCommand(name, desc) for name, desc in COMMANDS])


def build_application():
    load_dotenv()
    app = (Application.builder().token(os.environ["TELEGRAM_BOT_TOKEN"])
           .post_init(_register_commands)
           # Handle updates side by side, so button taps keep working while /morning is
           # still reading email (about a minute). Double taps stay safe: every status
           # change is one conditional UPDATE (see db.move_status).
           .concurrent_updates(True).build())
    me = filters.Chat(_chat_id())
    app.add_handler(CommandHandler(["start", "help"], cmd_help, filters=me))
    app.add_handler(CommandHandler("morning", cmd_morning, filters=me))
    app.add_handler(CommandHandler("checknew", cmd_checknew, filters=me))
    app.add_handler(CommandHandler("checkexisting", cmd_checkexisting, filters=me))
    app.add_handler(CallbackQueryHandler(on_button))
    # Only react to plain text from MY chat: anyone can find a bot and message it.
    app.add_handler(MessageHandler(filters.Chat(_chat_id()) & filters.TEXT & ~filters.COMMAND, on_text))
    return app


if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    print("Inbox Butler is listening for taps. Ctrl+C to stop.")
    build_application().run_polling()
