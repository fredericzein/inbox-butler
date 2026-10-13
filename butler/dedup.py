"""Drop proposals whose title matches an open Todoist task or a recent past proposal.

Why simple word matching and not another LLM call: the extractor already sees my open Todoist
tasks, so it handles "same meaning, different words". This is a cheap, predictable safety net,
and it's the only check that sees past proposals (e.g. ones I skipped).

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


def similarity(a, b):
    """Share of words two titles have in common (0.0 = nothing, 1.0 = same words)."""
    wa, wb = words(a), words(b)
    if not wa or not wb:
        return 0.0
    return len(wa & wb) / len(wa | wb)


def is_same(a, b):
    """Same task if most words overlap, or one title's words (2+) all appear in the other.

    The second rule catches short titles: "Submit DMD" vs "Submit DMD form".
    """
    if similarity(a, b) >= THRESHOLD:
        return True
    wa, wb = words(a), words(b)
    smaller, bigger = (wa, wb) if len(wa) <= len(wb) else (wb, wa)
    return len(smaller) >= 2 and smaller <= bigger


def find_match(title, existing_titles):
    """Return the first existing title that looks like the same task, or None."""
    for other in existing_titles:
        if is_same(title, other):
            return other
    return None


def remove_duplicates(proposals, open_task_titles, past_titles):
    """Returns (kept, dropped). Each dropped item is (proposal, matching title).

    Only "new" proposals are checked: an "update" is meant to point at an existing task.
    Also catches two emails in the same batch producing the same to-do.
    """
    kept, dropped = [], []
    seen = list(open_task_titles) + list(past_titles)
    for p in proposals:
        if p["action"] == "new":
            match = find_match(p["title"], seen)
            if match:
                dropped.append((p, match))
                continue
            seen.append(p["title"])
        kept.append(p)
    return kept, dropped


if __name__ == "__main__":
    examples = [
        ("Pay Conservice utility bill", "Pay Conservice bill"),
        ("Pay Conservice utility bill", "Pay the Conservice utility bill"),
        ("Submit DMD", "Submit DMD form"),
        ("Pay rent", "Pay Conservice bill"),
        ("Ping Joelle about Amazon", "Follow up with Joelle on Amazon"),
    ]
    for a, b in examples:
        verdict = "DUPLICATE" if is_same(a, b) else "different"
        print(f"{similarity(a, b):.2f} {verdict}:  {a!r} vs {b!r}")
