"""Run the pipeline once, right now.

Usage:  uv run python scripts/run_once.py --dry-run --fixtures

--fixtures  read emails from tests/fixtures/*.json instead of Gmail
--dry-run   print the proposals as a table instead of sending them (never writes to Todoist)

For now only --dry-run exists; sending the digest arrives in Milestone 3.
"""

import argparse
import json
import logging
import sys
import textwrap
from pathlib import Path

# Scripts live outside the butler package, so add the project root to the import path.
PROJECT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_DIR))

from butler import extractor, gmail_client, todoist_client  # noqa: E402

FIXTURES_DIR = PROJECT_DIR / "tests" / "fixtures"


def load_fixtures():
    emails = [json.loads(p.read_text()) for p in sorted(FIXTURES_DIR.glob("*.json"))]
    if not emails:
        sys.exit(f"No fixtures in {FIXTURES_DIR}. Run: uv run python scripts/save_fixtures.py")
    return emails


def _cut(text, width):
    text = " ".join(str(text).split())
    return text if len(text) <= width else text[: width - 1] + "…"


def print_table(proposals, emails, skipped):
    print(f"\n{len(proposals)} proposals from {len(emails)} emails\n")
    if proposals:
        header = f"{'#':>2}  {'ACTION':<6}  {'CONF':>4}  {'DUE':<10}  {'TITLE':<45}  REASON"
        print(header)
        print("-" * (len(header) + 40))
        for i, p in enumerate(proposals, start=1):
            due = p["due_date"] or "-"
            if p["action"] == "update":
                due = p["changes"].get("due_date", due)
            print(f"{i:>2}  {p['action']:<6}  {p['confidence']:>4.2f}  {due:<10}  "
                  f"{_cut(p['title'], 45):<45}  {_cut(p['reason'], 60)}")
            if p["action"] == "update":
                print(f"{'':>4}↳ updates task {p['task_id']}: {p['changes']}")
            source = f"{_cut(p['email_from'], 35)} | {_cut(p['email_subject'], 50)}"
            print(textwrap.indent(f"from: {source}\n{p['email_link']}", " " * 4))
            print()

    # Emails that produced nothing: handy to check that newsletters/receipts were ignored.
    used = {p["email_id"] for p in proposals} | set(skipped)
    ignored = [e for e in emails if e["id"] not in used]
    if ignored:
        print(f"Ignored ({len(ignored)}):")
        for e in ignored:
            print(f"  - {_cut(e.get('subject') or '(no subject)', 70)}  [{_cut(e.get('from', ''), 35)}]")
    if skipped:
        print(f"\nSkipped after failed extraction ({len(skipped)}): {', '.join(skipped)}")


def main():
    parser = argparse.ArgumentParser(description="Run the Inbox Butler pipeline once.")
    parser.add_argument("--dry-run", action="store_true", help="print instead of sending")
    parser.add_argument("--fixtures", action="store_true", help="use tests/fixtures/*.json")
    args = parser.parse_args()

    if not args.dry_run:
        sys.exit("Only --dry-run is supported until Milestone 3.")

    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")

    if args.fixtures:
        emails = load_fixtures()
    else:
        emails = gmail_client.list_full(gmail_client.get_service(), max_results=15)

    open_tasks = todoist_client.list_open_tasks()  # read-only
    print(f"Extracting from {len(emails)} emails ({len(open_tasks)} open Todoist tasks)…")
    proposals, skipped = extractor.extract(emails, open_tasks)
    print_table(proposals, emails, skipped)


if __name__ == "__main__":
    main()
