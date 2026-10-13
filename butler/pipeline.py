"""The fetch → extract → dedup steps, shared by scripts/run_once.py and the bot's /checknew.

Smoke test:  uv run python -m butler.pipeline   (uses fixtures, prints counts only, sends nothing)
"""

import json
import logging
from datetime import datetime, timedelta
from pathlib import Path

from butler import db, dedup, extractor, gmail_client, todoist_client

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


def find_proposals(emails):
    """Returns (proposals, skipped_email_ids, duplicates). Reads Todoist, never writes to it.

    `duplicates` is a list of (proposal, matching title) that were dropped by dedup.
    """
    open_tasks = todoist_client.list_open_tasks()
    proposals, skipped = extractor.extract(emails, open_tasks)
    proposals, duplicates = dedup.remove_duplicates(
        proposals,
        open_task_titles=[t["content"] for t in open_tasks],
        past_titles=db.recent_proposal_titles(days=PAST_PROPOSAL_DAYS),
    )
    for p, match in duplicates:
        log.info("email %s: dropped duplicate of %r", p["email_id"], match)
    return proposals, skipped, duplicates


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
