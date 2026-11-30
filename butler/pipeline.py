"""The fetch → extract → dedup steps, shared by scripts/run_once.py and the bot's /checknew.

Smoke test:  uv run python -m butler.pipeline   (uses fixtures, prints counts only, sends nothing)
"""

import json
import logging
from datetime import date, datetime, timedelta
from pathlib import Path

from butler import calendar_client, db, dedup, extractor, followups, gmail_client, todoist_client
from butler.calendar_client import format_time, proposal_times

log = logging.getLogger(__name__)

FIXTURES_DIR = Path(__file__).resolve().parent.parent / "tests" / "fixtures"
FIRST_RUN_HOURS = 24
PAST_PROPOSAL_DAYS = 30  # older proposals don't block new ones (monthly bills recur)


def load_fixtures():
    return [json.loads(p.read_text()) for p in sorted(FIXTURES_DIR.glob("*.json"))]


def fetch_emails(use_fixtures=False):
    """Emails to process: fixtures, or new Primary-inbox mail since the last successful run.

    First run ever: the last 24h. Emails already processed are dropped either way
    (fixtures excluded, so tests can be repeated).
    """
    if use_fixtures:
        return load_fixtures()
    since = db.last_successful_run() or datetime.now() - timedelta(hours=FIRST_RUN_HOURS)
    emails = gmail_client.fetch_emails_since(gmail_client.get_service(), since)
    done = db.processed_ids([e["id"] for e in emails])
    return [e for e in emails if e["id"] not in done]


def find_proposals(emails, with_followups=False, remember=True):
    """Returns (proposals, skipped_email_ids, duplicates). Reads Todoist, never writes to it.

    `duplicates` is a list of (proposal, matching title) that were dropped by dedup.
    with_followups: also look in my Sent folder for unanswered emails (M7, real Gmail only).
    remember=False (dry runs): follow-up "no" answers aren't stored, so nothing is written.
    """
    open_tasks = todoist_client.list_open_tasks()
    proposals, skipped = extractor.extract(emails, open_tasks)
    if with_followups:
        proposals += find_followups(remember)
    proposals, duplicates = dedup.remove_duplicates(
        proposals,
        open_task_titles=[t["content"] for t in open_tasks],
        past_proposals=db.recent_proposals(days=PAST_PROPOSAL_DAYS),
        open_tasks=open_tasks,
    )
    proposals, on_calendar = check_calendar(proposals)
    duplicates += on_calendar
    for p, match in duplicates:
        log.info("email %s: dropped duplicate of %r", p["email_id"], match)
    return proposals, skipped, duplicates


def find_followups(remember=True):
    """Follow-up proposals, or [] if that part fails: it must never stop the morning session."""
    try:
        return followups.find_followups(remember=remember)
    except Exception as e:
        log.warning("follow-ups skipped this time (%s)", type(e).__name__)
        return []


def _overlaps(a_start, a_end, b_start, b_end):
    return a_start < b_end and b_start < a_end


def check_calendar(proposals, events_on=None):
    """Compare event proposals with my calendar (read-only). Returns (kept, already_there).

    - already on my calendar (same day, similar title) → dropped and listed
    - overlaps a timed event I already have → kept, with a ⚠️ conflict note
    If the calendar can't be read, events are kept with a note saying so.
    """
    events_on = events_on or calendar_client.events_on
    by_day, kept, already = {}, [], []
    for p in proposals:
        if p["action"] != "event":
            kept.append(p)
            continue
        day = p["date"]
        try:
            if day not in by_day:
                by_day[day] = events_on(date.fromisoformat(day))
        except Exception as e:
            log.warning("calendar check failed (%s)", type(e).__name__)
            p["conflicts"] = ["(couldn't check your calendar)"]
            kept.append(p)
            continue
        mine = by_day[day]
        twin = next((e for e in mine if dedup.is_same(p["title"], e["title"])), None)
        if twin:
            already.append((p, f"already on your calendar: {twin['title']}"))
            continue
        if p.get("start_time"):
            start, end = proposal_times(p)
            p["conflicts"] = [f"{e['title']} {format_time(e)}" for e in mine
                              if not e["all_day"] and _overlaps(start, end, e["start"], e["end"])]
        kept.append(p)
    return kept, already


def record_success(started_at, emails, proposals, skipped):
    """Call after the digest was sent: remember the emails and when this run started.

    Emails that failed extraction are NOT marked, so you can see their IDs in the warning.
    """
    db.mark_processed([e["id"] for e in emails if e["id"] not in set(skipped)])
    db.record_run(started_at, len(emails), len(proposals), len(skipped))


if __name__ == "__main__":
    emails = fetch_emails(use_fixtures=True)
    proposals, skipped, duplicates = find_proposals(emails)
    print(f"{len(emails)} emails → {len(proposals)} proposals, "
          f"{len(duplicates)} duplicates dropped, {len(skipped)} skipped")
