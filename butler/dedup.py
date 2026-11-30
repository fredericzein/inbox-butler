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


def remove_duplicates(proposals, open_task_titles, past_proposals):
    """Returns (kept, dropped). Each dropped item is (proposal, matching title).

    Also catches two emails in the same batch producing the same to-do or update.
    """
    kept, dropped = [], []
    seen_titles = list(open_task_titles) + [p["title"] for p in past_proposals if p["action"] == "new"]
    seen_updates = {update_key(p) for p in past_proposals if p["action"] == "update"}
    seen_events = [p for p in past_proposals if p["action"] == "event"]
    for p in proposals:
        if p["action"] == "event":
            # Same day + similar title as an event proposed before (any status) or in this batch.
            twin = next((e for e in seen_events if e["date"] == p["date"] and is_same(p["title"], e["title"])), None)
            if twin:
                dropped.append((p, f"event already proposed: “{twin['title']}”"))
                continue
            seen_events.append(p)
            kept.append(p)
            continue
        if p["action"] == "reply":
            kept.append(p)  # each email is only processed once; cross-section rules come in M5
            continue
        if p["action"] == "new":
            match = find_match(p["title"], seen_titles)
            if match:
                dropped.append((p, match))
                continue
            seen_titles.append(p["title"])
        else:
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
