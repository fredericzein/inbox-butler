"""Telegram bot: sends the digest and handles the Add / Skip / deadline buttons.

This is the long-running entry point (started at login by launchd, see scripts/install_launchd.sh):
  - listens for button taps and commands
  - runs the pipeline every day at 07:30 (America/New_York)
  - every 30 min (and right after startup): runs it if the last successful run was >20h ago,
    which catches up after the Mac slept through 07:30

Run it by hand:    uv run python -m butler.bot                  (Ctrl+C to stop)
Send one digest:   uv run python scripts/run_once.py            (see that file)

Commands in the chat (only answered for TELEGRAM_CHAT_ID):
  /checknew       run the pipeline now on new email since the last run and send a digest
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
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import requests
from dotenv import load_dotenv
from telegram import Bot, BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler, ContextTypes,
                          MessageHandler, filters)

from butler import db, pipeline, todoist_client

# Fixed name: run with `-m`, __name__ would be "__main__" and fall outside the "butler" logs.
log = logging.getLogger("butler.bot")

TIMEZONE = ZoneInfo("America/New_York")
DAILY_AT = time(7, 30, tzinfo=TIMEZONE)
CATCH_UP_AFTER = timedelta(hours=20)
CATCH_UP_CHECK_EVERY = timedelta(minutes=30)

# Only one pipeline run at a time (e.g. /checknew during the morning run).
_run_lock = asyncio.Lock()
_last_failure_notice = None  # date we last warned about a failed run (max one warning a day)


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
    """The text of one proposal message. HTML mode, so every email field is escaped."""
    e = html.escape
    if p["action"] == "update":
        before, changes = p["before"], p["changes"]
        head = f"🔄 <b>Update:</b> {e(before['title'])}\n"
        if "title" in changes:
            head += f"✏️ Title: {e(before['title'])} → <b>{e(changes['title'])}</b>\n"
        if "due_date" in changes:
            head += f"📅 Due: {_due_or_none(before['due_date'])} → <b>{_pretty(changes['due_date'])}</b>\n"
    else:
        due = f"{_pretty(p['due_date'])} (suggested)" if p.get("due_date") else "none suggested"
        head = f"📝 <b>{e(p['title'])}</b>\n📅 Due: {due}\n"
    return (
        head +
        f"✉️ {e(p['email_from'])}\n"
        f"      <i>{e(p['email_subject'])}</i>\n"
        f"💬 {e(p['reason'])}\n"
        f'🔗 <a href="{e(p["email_link"])}">Open email</a>'
    )


def first_keyboard(p, pid):
    """[✅ Add] [⏭ Skip] for new tasks, [🔄 Update] [⏭ Skip] for updates."""
    first = (InlineKeyboardButton("🔄 Update", callback_data=f"upd:{pid}") if p["action"] == "update"
             else InlineKeyboardButton("✅ Add", callback_data=f"add:{pid}"))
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


# ---------- Sending the digest ----------

async def send_digest(proposals, duplicates=(), bot=None):
    """Save each proposal in SQLite and send: one header + one message per proposal,
    then a note listing anything dropped as a duplicate (so nothing disappears silently).

    Pass `bot` when already inside the running bot (/checknew); scripts leave it out.
    Returns how many items (new tasks + updates) were sent.
    """
    if bot is None:
        load_dotenv()
        async with Bot(os.environ["TELEGRAM_BOT_TOKEN"]) as bot:
            return await _send_digest(bot, proposals, duplicates)
    return await _send_digest(bot, proposals, duplicates)


def render_duplicates(duplicates):
    lines = [f"• <i>{html.escape(p['title'])}</i> ≈ {html.escape(match)}" for p, match in duplicates]
    return "🔁 <b>Skipped as duplicate</b> (already a task or proposed recently):\n" + "\n".join(lines)


async def _send_digest(bot, proposals, duplicates=()):
    chat_id = _chat_id()
    today = date.today().strftime("%a %-d %b")
    if not proposals:
        text = f"📬 <b>Inbox Butler</b> · {today}\nNothing today ✅"
        if duplicates:
            text += "\n\n" + render_duplicates(duplicates)
        await bot.send_message(chat_id, text, parse_mode=ParseMode.HTML)
        return 0
    n = len(proposals)
    await bot.send_message(chat_id, f"📬 <b>Inbox Butler</b> · {today} · {n} item{'s' if n > 1 else ''}",
                           parse_mode=ParseMode.HTML)
    for p in proposals:
        pid = db.add_proposal(p)
        msg = await bot.send_message(chat_id, render_proposal(p), parse_mode=ParseMode.HTML,
                                     reply_markup=first_keyboard(p, pid),
                                     disable_web_page_preview=True)
        db.set_message_id(pid, msg.message_id)
    if duplicates:
        await bot.send_message(chat_id, render_duplicates(duplicates), parse_mode=ParseMode.HTML)
    return n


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


async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()  # stops the loading spinner on the button
    if update.effective_chat.id != _chat_id():
        return
    kind, pid, *rest = query.data.split(":")
    p = db.get_proposal(int(pid))
    if p is None:
        return

    if kind == "skip":
        if db.move_status(p["id"], ["pending", "awaiting_date"], "skipped"):
            await _edit(context.bot, p, "<b>Skipped ⏭</b>")
    elif kind == "upd" and p["action"] == "update":
        await apply_update(context.bot, p)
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
    ("checknew", "Check new email (since the last run) for to-dos now"),
    ("checkexisting", "List my open Todoist tasks"),
    ("help", "What can this bot do?"),
]


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    lines = [f"/{name}: {desc}" for name, desc in COMMANDS]
    await update.message.reply_text("📬 Inbox Butler\n\n" + "\n".join(lines))


async def run_pipeline(bot, reason):
    """Fetch → extract → dedup → send digest → remember. Used by the daily job, the
    catch-up check and /checknew. Returns False if a run was already in progress."""
    global _last_failure_notice
    if _run_lock.locked():
        return False
    async with _run_lock:
        log.info("pipeline run started (%s)", reason)
        started_at = datetime.now()
        try:
            # Gmail, Todoist and Parley calls are slow and not async: run them in a worker
            # thread so the bot keeps answering button taps meanwhile.
            emails = await asyncio.to_thread(pipeline.fetch_emails)
            proposals, skipped, duplicates = await asyncio.to_thread(pipeline.find_proposals, emails)
            await send_digest(proposals, duplicates, bot=bot)
            pipeline.record_success(started_at, emails, proposals, skipped)
        except Exception:
            log.exception("pipeline run failed (%s)", reason)
            if _last_failure_notice != date.today():  # don't repeat the warning every 30 min
                _last_failure_notice = date.today()
                await bot.send_message(_chat_id(), "⚠️ Inbox Butler run failed. Details are in "
                                                   "~/Library/Logs/inbox-butler.log. I'll keep retrying.")
            return True
        log.info("pipeline run done: %d emails, %d items, %d skipped",
                 len(emails), len(proposals), len(skipped))
        if skipped:
            await bot.send_message(_chat_id(), f"⚠️ {len(skipped)} email(s) couldn't be processed and were skipped.")
        return True


async def daily_job(context: ContextTypes.DEFAULT_TYPE):
    await run_pipeline(context.bot, "daily 07:30")


async def catch_up_job(context: ContextTypes.DEFAULT_TYPE):
    """Runs every 30 min: if the Mac slept through 07:30, the last run is >20h old → run now."""
    last = db.last_successful_run()
    if last is None or datetime.now() - last > CATCH_UP_AFTER:
        await run_pipeline(context.bot, f"catch-up, last run {last or 'never'}")


async def cmd_checknew(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if _run_lock.locked():
        await update.message.reply_text("⏳ A check is already running, the digest is on its way.")
        return
    await update.message.reply_text("🔎 Checking new email since the last run… (about a minute)")
    await run_pipeline(context.bot, "/checknew")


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
           .post_init(_register_commands).build())
    me = filters.Chat(_chat_id())
    app.add_handler(CommandHandler(["start", "help"], cmd_help, filters=me))
    app.add_handler(CommandHandler("checknew", cmd_checknew, filters=me))
    app.add_handler(CommandHandler("checkexisting", cmd_checkexisting, filters=me))
    app.add_handler(CallbackQueryHandler(on_button))
    # Only react to plain text from MY chat: anyone can find a bot and message it.
    app.add_handler(MessageHandler(filters.Chat(_chat_id()) & filters.TEXT & ~filters.COMMAND, on_text))

    app.job_queue.run_daily(daily_job, time=DAILY_AT, name="daily")
    app.job_queue.run_repeating(catch_up_job, interval=CATCH_UP_CHECK_EVERY, first=10, name="catch-up")
    return app


def setup_logging():
    logging.basicConfig(level=logging.WARNING,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("butler").setLevel(logging.INFO)  # our own logs: IDs/counts only, no bodies
    # httpx logs every request URL at INFO, and Telegram URLs contain the bot token. Keep it quiet.
    logging.getLogger("httpx").setLevel(logging.WARNING)


if __name__ == "__main__":
    setup_logging()
    log.info("Inbox Butler started: daily at %s %s, catch-up after %s",
             DAILY_AT.strftime("%H:%M"), TIMEZONE.key, CATCH_UP_AFTER)
    print("Inbox Butler is running. Ctrl+C to stop.", flush=True)
    build_application().run_polling()
