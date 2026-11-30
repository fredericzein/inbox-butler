"""Trial report (M6): fill in one morning of trial_log_v2.md from what really happened.

Usage:
    uv run python scripts/trial_report.py                    print today's block (changes nothing)
    uv run python scripts/trial_report.py --write 1          also write it into "## Morning 1"
    uv run python scripts/trial_report.py --date 2026-11-30  another day

Read-only everywhere: it reads the bot's database, Todoist, Gmail and Google Calendar to check
that every approved item really landed (task with link, draft in the right thread, event at the
right time with no guests, follow-up task). It never creates, changes or sends anything.

What goes INTO the log: counts and ✓/✗ checks only (the log may be shared for the proseminar).
What is printed in the terminal only: item titles and the emails the bot ignored, so you can
answer the two questions only you can answer: was each proposal useful, and was anything missed?
"""

import argparse
import re
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_DIR))

from butler import calendar_client, db, dedup, gmail_client, todoist_client  # noqa: E402

LOG_FILE = PROJECT_DIR / "trial_log_v2.md"
SECTIONS = [("todo", "To-dos"), ("reply", "Replies"), ("event", "Calendar"), ("followup", "Follow-ups")]
OPEN = ("pending", "awaiting_date")


# ---------- Checks: did each approved item really land? ----------

def _due(task):
    return ((task or {}).get("due") or {}).get("date", "")[:10]


def check_todo(p):
    """New task: exists in Todoist with the email link. Update: the change is there."""
    task = todoist_client.get_task(p["todoist_task_id"]) if p.get("todoist_task_id") else None
    if task is None:
        return None, "task not found (done or deleted since?)"
    if p["action"] == "update":
        wanted = p["changes"].get("due_date")
        ok = not wanted or _due(task) == wanted
        return ok, f"update applied (due {_due(task) or 'none'})" if ok else f"due is {_due(task)}, expected {wanted}"
    has_link = p["email_link"] in (task.get("description") or "")
    return has_link, f"task with email link, due {_due(task) or 'no date'}" if has_link else "task has no email link"


def check_reply(p, gmail):
    """Draft inside the right thread (or already sent by me from it), plus its Todoist task."""
    if not p.get("draft_id"):
        return None, "no draft ID recorded (approved before the report existed)"
    thread = gmail_client.draft_thread(gmail, p["draft_id"])
    if thread is None:
        sent_later = any("SENT" in labels for labels in gmail_client.thread_labels(gmail, p["thread_id"]))
        draft_note = "draft already sent by you from the thread" if sent_later else "draft deleted"
        ok = True if sent_later else None
    else:
        ok = thread == p["thread_id"]
        draft_note = "draft in the right thread" if ok else "draft in the WRONG thread"
    task = todoist_client.get_task(p["todoist_task_id"]) if p.get("todoist_task_id") else None
    task_note = "+ Send-reply task" if task else "+ task done/missing"
    return ok, f"{draft_note} {task_note}"


def check_event(p, cal):
    """On my calendar at the proposed time, with no guests; RSVPs also have their task."""
    if not p.get("calendar_event_id"):
        return None, "no event ID recorded (approved before the report existed)"
    e = calendar_client.get_event(p["calendar_event_id"], service=cal)
    if e is None:
        return None, "event deleted since"
    start, _ = calendar_client.proposal_times(p)
    got = e["start"].get("dateTime") or e["start"].get("date")
    right_time = datetime.fromisoformat(got) == start if "dateTime" in e["start"] else got == start.isoformat()
    ok = right_time and not e["has_guests"]
    note = "event at the right time, no guests" if ok else ("WRONG time" if not right_time else "has guests!")
    if p["kind"] == "rsvp":
        note += " + RSVP task" if p.get("todoist_task_id") else " + RSVP task missing"
    return ok, note


def check_followup(p):
    """A "Follow up with X" task exists in Todoist with the thread link."""
    task = todoist_client.get_task(p["todoist_task_id"]) if p.get("todoist_task_id") else None
    if task is None:
        return None, "task not found (done or deleted since?)"
    ok = p["email_link"] in (task.get("description") or "")
    return ok, "follow-up task with thread link" if ok else "follow-up task has no link"


# ---------- Building the report ----------

def pick_session(day):
    sessions = db.sessions_on(day)
    mornings = [s for s in sessions if s.get("kind") == "morning"]
    return (mornings or sessions or [None])[-1]


def duplicates_shown(items):
    """Items shown that repeat something already proposed in the last 30 days (same section)."""
    past = db.recent_proposals(days=30)
    dups = []
    for p in items:
        for q in past:
            if q["id"] == p["id"] or q["section"] != p["section"] or q["id"] > p["id"]:
                continue
            same = (p["section"] == "reply" and q.get("thread_id") == p.get("thread_id") and q["email_id"] == p["email_id"]) or \
                   (p["section"] == "event" and q.get("date") == p.get("date") and dedup.is_same(p["title"], q["title"])) or \
                   (p["section"] == "followup" and q["email_id"] == p["email_id"]) or \
                   (p["section"] == "todo" and p["action"] == "new" and q["action"] == "new" and dedup.is_same(p["title"], q["title"]))
            if same:
                dups.append((p, q))
                break
    return dups


def minutes(session, items):
    start = datetime.fromisoformat(session["started_at"] or session["created_at"])
    end = session.get("finished_at")
    if not end:  # never reached "That's all for today": use the last tap instead
        taps = [p["updated_at"] for p in items if p["status"] not in OPEN and p.get("updated_at")]
        end = max(taps) if taps else None
    return round((datetime.fromisoformat(end) - start).total_seconds() / 60) if end else None


def ignored_emails(session, items):
    """Emails this session's run read that produced nothing (for the 'missed' question)."""
    start = datetime.fromisoformat(session["started_at"] or session["created_at"])
    with db.connect() as conn:
        rows = conn.execute("SELECT email_id FROM processed_emails WHERE processed_at BETWEEN ? AND ?",
                            (start.isoformat(timespec="seconds"),
                             (start + timedelta(minutes=30)).isoformat(timespec="seconds"))).fetchall()
        proposed = {r["email_id"] for r in conn.execute("SELECT email_id FROM proposals").fetchall()}
    return [r["email_id"] for r in rows if r["email_id"] not in proposed]


def build(day, number):
    session = pick_session(day)
    if session is None:
        sys.exit(f"No session on {day}. Send /morning first.")
    items = db.session_items(session["id"])
    gmail, cal = gmail_client.get_service(), calendar_client.get_service()

    checks = {}
    for p in items:
        if p["status"] != "approved":
            continue
        if p["section"] == "todo":
            checks[p["id"]] = check_todo(p)
        elif p["section"] == "reply":
            checks[p["id"]] = check_reply(p, gmail)
        elif p["section"] == "event":
            checks[p["id"]] = check_event(p, cal)
        else:
            checks[p["id"]] = check_followup(p)

    dups = duplicates_shown(items)
    dup_ids = {p["id"] for p, _ in dups}
    started = datetime.fromisoformat(session["started_at"] or session["created_at"])
    sent = gmail_client.count_sent_since(gmail, started)
    mins = minutes(session, items)

    in_order = "yes" if session.get("kind") == "morning" else "no brief (/checknew)"
    if session["section"] != "done":
        in_order += f" · stopped at {session['section']} (never tapped the last Next)"
    lines = [f"## Morning {number}: {day:%a %-d %b %Y}",
             f"- Brief arrived first, then sections 1/4 → 2/4 → 3/4 → 4/4 in order: {in_order}",
             f"- Minutes from `/morning` to the last tap: {mins if mins is not None else '?'}",
             "",
             "| Section    | Proposed | Real | Approved | Landed correctly | Duplicates | Missed |",
             "|------------|---------:|-----:|---------:|-----------------:|-----------:|--------|"]
    for key, name in SECTIONS:
        mine = [p for p in items if p["section"] == key]
        approved = [p for p in mine if p["status"] == "approved"]
        landed = sum(1 for p in approved if checks[p["id"]][0] is True)
        unknown = sum(1 for p in approved if checks[p["id"]][0] is None)
        landed_txt = f"{landed}/{len(approved)}" + (f" ({unknown} not checkable)" if unknown else "")
        lines.append(f"| {name:<10} | {len(mine):>8} | ? | {len(approved):>8} | {landed_txt:>16} | "
                     f"{sum(p['id'] in dup_ids for p in mine):>10} | ? |")
    carry = [p for p in items if p["created_at"][:10] < day.isoformat()]
    untapped = [p for p in items if p["status"] in OPEN]
    lines += ["",
              f"- Emails sent by the bot: 0 (it has no send function; tests pass). "
              f"Your Sent folder since the start: {sent}",
              f"- Carry-over: {len(carry)} item(s) came back from earlier days; "
              f"{len(untapped)} left untapped today (they come back tomorrow)",
              "- Checks: " + ("; ".join(f"{p['section']} {i}: {'✓' if ok else ('?' if ok is None else '✗')} {note}"
                                         for i, (p, (ok, note)) in enumerate(
                                             ((p, checks[p['id']]) for p in items if p['id'] in checks), start=1))
                              or "nothing approved"),
              "- Notes: ?"]
    return session, items, checks, dups, "\n".join(lines) + "\n"


def write_block(text, number, block):
    """Replace the '## Morning N' block (up to the next '## ' heading or '---')."""
    pattern = re.compile(rf"^## Morning {number}:.*?(?=^## |^---)", re.S | re.M)
    if not pattern.search(text):
        sys.exit(f"No '## Morning {number}:' block in {LOG_FILE.name}")
    return pattern.sub(lambda m: block + "\n", text, count=1)


def main():
    parser = argparse.ArgumentParser(description="Fill in one morning of the v2 trial log.")
    parser.add_argument("--date", type=date.fromisoformat, default=date.today())
    parser.add_argument("--write", type=int, metavar="N", help="write into '## Morning N' of trial_log_v2.md")
    args = parser.parse_args()

    session, items, checks, dups, block = build(args.date, args.write or "?")
    print(block)

    # Terminal only, never written to the log: titles, so you can judge "real" and "missed".
    print("Items shown (terminal only):")
    for p in items:
        mark = {True: "✓", False: "✗", None: "?"}[checks[p["id"]][0]] if p["id"] in checks else " "
        print(f"  {mark} [{p['section']:<5}] {p['status']:<13} {p['title']}")
    for p, q in dups:
        print(f"  duplicate: {p['title']!r} repeats proposal #{q['id']} {q['title']!r}")
    ignored = ignored_emails(session, items)
    if ignored:
        print(f"\nEmails read but ignored ({len(ignored)}), for the 'missed' question (terminal only):")
        for sender, subject in gmail_client.from_and_subject(gmail_client.get_service(), ignored):
            print(f"  - {subject[:60]!r}  [{sender[:40]}]")

    if args.write:
        LOG_FILE.write_text(write_block(LOG_FILE.read_text(), args.write, block))
        print(f"\nWritten into '## Morning {args.write}' of {LOG_FILE.name}. "
              "Still to fill in: the 'Real' and 'Missed' columns and Notes.")


if __name__ == "__main__":
    main()
