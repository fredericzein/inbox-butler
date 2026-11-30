"""Drop proposals that were already handled.

- "new": title matches an open Todoist task or a recent past proposal.
- "update": the same change to the same task was already proposed recently.
- "event": same day and similar title as an event proposed recently (M4).

Why simple word matching and not another LLM call: the extractor already sees my open Todoist
tasks, so it handles "same meaning, different words". This is a cheap, predictable safety net,
and it's the only check that sees past proposals (e.g. ones I skipped).

It leans towards "different" on purpose: a wrong "duplicate" silently loses a real to-do,
while a missed duplicate only costs one Skip tap. Dropped items are also listed in the digest.

Smoke test:  uv run python -m butler.dedup   (runs a few example comparisons)
"""

import re

from butler import db

# Two titles count as the same if at least this share of their meaningful words overlap.
THRESHOLD = 0.7

# Filler words that don't help tell two tasks apart.
STOPWORDS = {"a", "an", "the", "to", "for", "of", "my", "on", "in", "and", "with", "about",
             "re", "fwd", "your", "at", "by", "from"}


def words(title):
    """'Pay the Conservice bill!' -> {'pay', 'conservice', 'bill'}"""
    return {w for w in re.findall(r"[a-z0-9]+", title.lower()) if w not in STOPWORDS}


def numbers(title):
    """'Submit pset 3 for 6.036' -> {'3', '6', '036'}"""
    return {w for w in words(title) if any(c.isdigit() for c in w)}


def similarity(a, b):
    """Share of words two titles have in common (0.0 = nothing, 1.0 = same words)."""
    wa, wb = words(a), words(b)
    if not wa or not wb:
        return 0.0
    return len(wa & wb) / len(wa | wb)


def is_same(a, b):
    """Same task only if the numbers match exactly AND most words overlap.

    Numbers usually tell tasks apart ("problem set 3" vs "problem set 4"), so any
    difference in numbers, or a number on one side only, means different tasks.
    """
    if numbers(a) != numbers(b):
        return False
    return similarity(a, b) >= THRESHOLD


def find_match(title, existing_titles):
    """Return the first existing title that looks like the same task, or None."""
    for other in existing_titles:
        if is_same(title, other):
            return other
    return None


def update_key(p):
    """What makes two update proposals 'the same': same task, same changes."""
    return (p["task_id"], tuple(sorted(p["changes"].items())))


def remove_duplicates(proposals, open_task_titles, past_proposals, open_tasks=()):
    """Returns (kept, dropped). Each dropped item is (proposal, why / matching title).

    Rules, across all three sections (past = proposals from the last 30 days, any status):
    1. An email that already produced an item in a section never produces another one there.
    2. To-dos: title matches an open task, a past to-do or one earlier in this batch;
       updates: the same change to the same task.
    3. Replies: one per thread. Two emails of one thread in this batch → keep the first
       (Gmail lists newest first). A NEWER email in a thread with an older reply is kept;
       the bot then replaces the older card (db.supersede_replies).
    4. Events: same day + similar title as a past or batch event.
    5. A calendar "deadline" for something that is already a to-do (same email, or a similar
       title due that same day) → dropped: the to-do covers it.
    6. Follow-ups: none if an open task already says "Follow up with <same name>".
       (Rule 1 already stops a second follow-up for the same sent email.)
    `open_tasks` (Todoist task dicts) is only used for rule 5.
    """
    kept, dropped = [], []
    seen_email_sections = {(p["email_id"], db.SECTION_OF_ACTION[p["action"]]) for p in past_proposals}
    seen_titles = list(open_task_titles) + [p["title"] for p in past_proposals if p["action"] == "new"]
    seen_updates = {update_key(p) for p in past_proposals if p["action"] == "update"}
    seen_events = [p for p in past_proposals if p["action"] == "event"]
    seen_reply_threads = set()
    # For rule 5: every to-do we know of, as (title, due date).
    known_todos = ([(t["content"], ((t.get("due") or {}).get("date") or "")[:10]) for t in open_tasks] +
                   [(p["title"], p.get("due_date")) for p in past_proposals if p["action"] == "new"] +
                   [(p["title"], p.get("due_date")) for p in proposals if p["action"] == "new"])
    todo_emails = {p["email_id"] for p in proposals if p["action"] == "new"}

    for p in proposals:
        section = db.SECTION_OF_ACTION[p["action"]]
        if (p["email_id"], section) in seen_email_sections:
            dropped.append((p, "this email was already handled in this section"))
            continue

        if p["action"] == "event":
            if p["kind"] == "deadline":
                twin = next((t for t, due in known_todos if due == p["date"] and is_same(p["title"], t)), None)
                if p["email_id"] in todo_emails or twin:
                    dropped.append((p, f"already a to-do{': ' + twin if twin else ''}"))
                    continue
            twin = next((e for e in seen_events if e["date"] == p["date"] and is_same(p["title"], e["title"])), None)
            if twin:
                dropped.append((p, f"event already proposed: “{twin['title']}”"))
                continue
            seen_events.append(p)

        elif p["action"] == "reply":
            if p["thread_id"] in seen_reply_threads:
                dropped.append((p, "a newer email in this thread already has a reply"))
                continue
            seen_reply_threads.add(p["thread_id"])

        elif p["action"] == "followup":
            match = find_match(p["title"], open_task_titles)
            if match:
                dropped.append((p, f"already in Todoist: {match}"))
                continue

        elif p["action"] == "new":
            match = find_match(p["title"], seen_titles)
            if match:
                dropped.append((p, match))
                continue
            seen_titles.append(p["title"])

        else:  # update
            if update_key(p) in seen_updates:
                dropped.append((p, f"same update already proposed for “{p['title']}”"))
                continue
            seen_updates.add(update_key(p))

        kept.append(p)
    return kept, dropped


if __name__ == "__main__":
    examples = [
        # (title A, title B, should they count as the same task?)
        ("Pay Conservice utility bill", "Pay Conservice bill", True),
        ("Pay Conservice utility bill", "Pay the Conservice utility bill", True),
        ("Submit DMD Assignment 1", "Submit DMD Assignment 2", False),
        ("Submit DMD Assignment", "Submit DMD Assignment 2", False),
        ("Submit problem set 3 for 6.036", "Submit problem set 4 for 6.036", False),
        ("Submit problem set 3 for 6.036", "Submit 6.036 problem set 3", True),
        ("Pay October rent", "Pay November rent", False),
        ("Pay bill", "Pay Conservice bill", False),
        ("Pay rent", "Pay Conservice bill", False),
    ]
    all_ok = True
    for a, b, expected in examples:
        got = is_same(a, b)
        all_ok &= got == expected
        print(f"{'ok  ' if got == expected else 'FAIL'} {similarity(a, b):.2f} "
              f"{'DUPLICATE' if got else 'different'}:  {a!r} vs {b!r}")
    print("All examples OK" if all_ok else "Some examples FAILED")
