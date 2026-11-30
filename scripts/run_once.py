"""Run the pipeline once, right now.

Usage:  uv run python scripts/run_once.py [--dry-run] [--fixtures]

--fixtures  read emails from tests/fixtures/*.json instead of Gmail (new mail since the last run)
--dry-run   print the brief, the proposals and what each section would show, instead of
            sending (never sends to Telegram, never writes to SQLite, Todoist, Gmail or Calendar)

Only a live Gmail run (no flags) records the run and marks emails as processed.

Without --dry-run it sends the morning session (brief + sections) to Telegram. Then run `uv run python -m butler.bot` to
handle your taps. Nothing reaches Todoist without a tap.
"""

import argparse
import asyncio
import logging
import re
from datetime import date, datetime
import sys
import textwrap
from pathlib import Path

# Scripts live outside the butler package, so add the project root to the import path.
PROJECT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_DIR))

from butler import bot, brief, db, pipeline  # noqa: E402


def _cut(text, width):
    text = " ".join(str(text).split())
    return text if len(text) <= width else text[: width - 1] + "…"


def print_table(proposals, emails, skipped, duplicates):
    subjects = {e["id"]: e.get("subject") or "" for e in emails}
    print(f"\n{len(proposals)} proposals from {len(emails)} emails\n")
    if proposals:
        header = f"{'#':>2}  {'ACTION':<8}  {'CONF':>4}  {'DUE':<10}  {'TITLE':<45}  REASON"
        print(header)
        print("-" * (len(header) + 40))
        for i, p in enumerate(proposals, start=1):
            due = p["due_date"] or p.get("date") or "-"
            if p["action"] == "update":
                due = p["changes"].get("due_date", due)
            print(f"{i:>2}  {p['action']:<8}  {p['confidence']:>4.2f}  {due:<10}  "
                  f"{_cut(p['title'], 45):<45}  {_cut(p['reason'], 60)}")
            if p["action"] == "event":
                when = f"{p['start_time']}–{p['end_time']}" if p["start_time"] else "all day"
                extra = f" · RSVP by {p['rsvp_by']}" if p.get("rsvp_by") else ""
                print(f"{'':>4}↳ {p['kind']}: {when}{' · ' + p['location'] if p['location'] else ''}{extra}")
                for c in p["conflicts"]:
                    print(f"{'':>4}⚠️ conflicts with {c}")
            if p["action"] == "followup":
                print(f"{'':>4}↳ you wrote on {p['sent_on']}, no answer yet")
            if p["action"] == "update":
                for field, new in p["changes"].items():
                    print(f"{'':>4}↳ {field}: {p['before'][field] or '-'} → {new}  (task {p['task_id']})")
            # The subject is only printed here, in your own terminal; it's never stored or sent.
            subject = subjects.get(p['email_id'], '')
            source = f"{_cut(p['email_from'], 35)} | {_cut(subject, 50)}"
            print(textwrap.indent(f"from: {source}\n{p['email_link']}", " " * 4))
            print()

    # Emails that produced nothing: handy to check that newsletters/receipts were ignored.
    if duplicates:
        print(f"Dropped as duplicates ({len(duplicates)}):")
        for p, match in duplicates:
            print(f"  - {_cut(p['title'], 45)}  ≈ {_cut(match, 45)}")
        print()

    used = {p["email_id"] for p in proposals} | {p["email_id"] for p, _ in duplicates} | set(skipped)
    ignored = [e for e in emails if e["id"] not in used]
    if ignored:
        print(f"Ignored ({len(ignored)}):")
        for e in ignored:
            print(f"  - {_cut(e.get('subject') or '(no subject)', 70)}  [{_cut(e.get('from', ''), 35)}]")
    if skipped:
        print(f"\nSkipped after failed extraction ({len(skipped)}): {', '.join(skipped)}")


def strip_html(text):
    return re.sub(r"<[^>]+>", "", text)


def print_sections(new_proposals):
    """What the session would show, without changing anything (read-only look at SQLite)."""
    today = date.today()
    print(f"\nSession preview (cap {bot.CAP} per section):")
    for i, (key, title) in enumerate(bot.SECTIONS, start=1):
        if key in bot.COMING_SOON:
            print(f"  {i}/{len(bot.SECTIONS)} {title}: {bot.COMING_SOON[key]}")
            continue
        waiting = db.open_items(key, today)  # carry-overs from earlier sessions (read-only)
        todo = waiting + [p for p in new_proposals if bot.SECTION_OF_ACTION[p["action"]] == key]
        n_carry = min(len(waiting), bot.CAP)
        n_shown = min(len(todo), bot.CAP)
        print(f"  {i}/{len(bot.SECTIONS)} {title}: {n_shown} shown ({n_carry} carried over, {n_shown - n_carry} new), "
              f"{max(len(todo) - bot.CAP, 0)} wait for next time")


def main():
    parser = argparse.ArgumentParser(description="Run the Inbox Butler pipeline once.")
    parser.add_argument("--dry-run", action="store_true", help="print instead of sending")
    parser.add_argument("--fixtures", action="store_true", help="use tests/fixtures/*.json")
    args = parser.parse_args()

    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")

    started_at = datetime.now()  # saved as "since" for the next run, so nothing slips through
    emails = pipeline.fetch_emails(use_fixtures=args.fixtures)
    if args.fixtures and not emails:
        sys.exit("No fixtures yet. Run: uv run python scripts/save_fixtures.py")
    print(f"Extracting from {len(emails)} emails…")
    # Follow-ups come from the real Sent folder, so not with --fixtures. A dry run doesn't
    # remember the "no follow-up needed" answers (it writes nothing).
    proposals, skipped, duplicates = pipeline.find_proposals(
        emails, with_followups=not args.fixtures, remember=not args.dry_run)

    if args.dry_run:
        print("\n" + strip_html(brief.build_brief()))
        print_table(proposals, emails, skipped, duplicates)
        print_sections(proposals)
        return

    asyncio.run(bot.send_session(proposals, duplicates, with_brief=True))
    if not args.fixtures:
        pipeline.record_success(started_at, emails, proposals, skipped)
    print(f"Sent the session ({len(proposals)} new item(s)). To handle taps: uv run python -m butler.bot")
    if skipped:
        print(f"Skipped after failed extraction: {', '.join(skipped)}")


if __name__ == "__main__":
    main()
