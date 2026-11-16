"""The morning brief: today's Todoist tasks, today's calendar events, drafts waiting.

Read-only: it never writes anywhere and has no buttons.

Smoke test:  uv run python -m butler.brief   (prints the brief as Telegram would get it, in HTML)
"""

import html
import logging
from datetime import date, datetime

from butler import calendar_client, todoist_client
from butler.calendar_client import TIMEZONE
from butler.google_auth import LoginNeeded

log = logging.getLogger(__name__)

# Tasks created when I approve a reply (M3) start with this, so the brief can count them.
SEND_REPLY_PREFIX = "Send reply to"


def _due(task):
    """'2026-11-16' or '2026-11-16T10:00:00' (or '' if the task has no due date)."""
    return (task.get("due") or {}).get("date") or ""


def tasks_section(tasks, today: date):
    today_iso = today.isoformat()
    due_today = sorted((t for t in tasks if _due(t)[:10] == today_iso), key=_due)
    overdue = [t for t in tasks if _due(t) and _due(t)[:10] < today_iso]

    lines = [f"📋 <b>Today in Todoist</b> ({len(due_today)})"]
    for t in due_today:
        at = f"{_due(t)[11:16]} · " if len(_due(t)) > 10 else ""  # show a time if the task has one
        lines.append(f"• {at}{html.escape(t['content'])}")
    if not due_today:
        lines.append("• Nothing due today")
    if overdue:
        lines.append(f"⚠️ {len(overdue)} overdue")
    return lines


def events_section(events):
    lines = [f"📅 <b>Today's calendar</b> ({len(events)})"]
    for e in events:
        lines.append(f"• {calendar_client.format_time(e)} · {html.escape(e['title'])}")
    if not events:
        lines.append("• No events")
    return lines


def build_brief(today: date | None = None):
    """Return the brief as Telegram HTML. If one source fails, the rest is still shown."""
    today = today or datetime.now(TIMEZONE).date()
    parts = [f"☀️ <b>Good morning</b> · {today:%a %-d %b}"]

    try:
        tasks = todoist_client.list_open_tasks()
        parts.append("\n".join(tasks_section(tasks, today)))
        n_drafts = sum(t["content"].startswith(SEND_REPLY_PREFIX) for t in tasks)
    except Exception:
        log.exception("brief: couldn't read Todoist")
        parts.append("📋 ⚠️ Couldn't read Todoist.")
        n_drafts = 0

    try:
        parts.append("\n".join(events_section(calendar_client.events_on(today))))
    except LoginNeeded as e:
        log.warning("brief: %s", e)
        parts.append("📅 ⚠️ Calendar not connected yet: run <code>uv run python -m butler.google_auth</code>")
    except Exception:
        log.exception("brief: couldn't read the calendar")
        parts.append("📅 ⚠️ Couldn't read the calendar.")

    if n_drafts:
        parts.append(f"✉️ {n_drafts} draft{'s' if n_drafts > 1 else ''} waiting to be sent")
    return "\n\n".join(parts)


if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    print(build_brief())
