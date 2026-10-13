"""The fetch → extract steps, shared by scripts/run_once.py and the bot's /checknew command.

Smoke test:  uv run python -m butler.pipeline   (uses fixtures, prints counts only, sends nothing)
"""

import json
from datetime import datetime, timedelta
from pathlib import Path

from butler import extractor, gmail_client, todoist_client

FIXTURES_DIR = Path(__file__).resolve().parent.parent / "tests" / "fixtures"


def load_fixtures():
    return [json.loads(p.read_text()) for p in sorted(FIXTURES_DIR.glob("*.json"))]


def fetch_emails(use_fixtures=False, hours=24):
    """Emails to process: fixtures, or the last `hours` of Primary inbox.

    The 24h window is temporary: Step 5 switches to "since the last successful run".
    """
    if use_fixtures:
        return load_fixtures()
    since = datetime.now() - timedelta(hours=hours)
    return gmail_client.fetch_emails_since(gmail_client.get_service(), since)


def find_proposals(emails):
    """Returns (proposals, skipped_email_ids, open_tasks). Reads Todoist, never writes to it."""
    open_tasks = todoist_client.list_open_tasks()
    proposals, skipped = extractor.extract(emails, open_tasks)
    return proposals, skipped, open_tasks


if __name__ == "__main__":
    emails = fetch_emails(use_fixtures=True)
    proposals, skipped, open_tasks = find_proposals(emails)
    print(f"{len(emails)} emails, {len(open_tasks)} open tasks → "
          f"{len(proposals)} proposals, {len(skipped)} skipped")
