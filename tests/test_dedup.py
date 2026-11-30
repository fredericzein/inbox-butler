"""Never propose the same item twice: v1's title examples plus the cross-section rules (M5).

Run:  uv run pytest
"""

import asyncio
from datetime import date

import pytest

from butler import bot, db, dedup
from tests.test_session import FakeBot, temp_db  # noqa: F401  (temp_db is an autouse fixture)


# ---------- v1's examples (from dedup.py's smoke test) ----------

@pytest.mark.parametrize("a, b, same", [
    ("Pay Conservice utility bill", "Pay Conservice bill", True),
    ("Pay Conservice utility bill", "Pay the Conservice utility bill", True),
    ("Submit DMD Assignment 1", "Submit DMD Assignment 2", False),
    ("Submit DMD Assignment", "Submit DMD Assignment 2", False),
    ("Submit problem set 3 for 6.036", "Submit problem set 4 for 6.036", False),
    ("Submit problem set 3 for 6.036", "Submit 6.036 problem set 3", True),
    ("Pay October rent", "Pay November rent", False),
    ("Pay bill", "Pay Conservice bill", False),
    ("Pay rent", "Pay Conservice bill", False),
])
def test_v1_title_examples(a, b, same):
    assert dedup.is_same(a, b) == same


# ---------- Building blocks ----------

def todo(title, email="e1", due=None):
    return {"action": "new", "title": title, "email_id": email, "thread_id": "t" + email, "due_date": due,
            "task_id": None, "changes": {}}


def update(task_id="T1", email="e1", due="2026-12-01"):
    return {"action": "update", "title": "Pay bill", "email_id": email, "thread_id": "t" + email,
            "task_id": task_id, "changes": {"due_date": due}}


def reply(email="e1", thread="t1", name="Dana"):
    return {"action": "reply", "title": f"Reply to {name}", "email_id": email, "thread_id": thread,
            "to_name": name, "email_from": name, "reason": "Confirm Thursday", "confidence": 0.9,
            "email_link": f"https://mail.google.com/mail/u/0/#all/{thread}"}


def event(title="Guest lecture", day="2026-12-03", email="e1", kind="event"):
    return {"action": "event", "kind": kind, "title": title, "date": day, "email_id": email,
            "thread_id": "t" + email}


def run(proposals, open_titles=(), past=(), open_tasks=()):
    kept, dropped = dedup.remove_duplicates(list(proposals), list(open_titles), list(past), list(open_tasks))
    return kept, [why for _, why in dropped]


# ---------- Rule 1: an email is handled once per section ----------

def test_email_already_handled_in_a_section_is_dropped_there_only():
    past = [dict(reply(), status="skipped")]
    kept, why = run([reply(), todo("Send signed form")], past=past)
    assert [p["action"] for p in kept] == ["new"]  # its to-do is still welcome
    assert why == ["this email was already handled in this section"]


# ---------- Rule 2: to-dos and updates (v1 behaviour) ----------

def test_todo_matching_open_task_past_or_batch_is_dropped():
    kept, why = run([todo("Pay Conservice bill", "e1"), todo("Pay the Conservice bill", "e2"),
                     todo("Pay October rent", "e3")],
                    open_titles=["Submit problem set 3"])
    assert [p["title"] for p in kept] == ["Pay Conservice bill", "Pay October rent"]
    kept, _ = run([todo("Submit problem set 3", "e9")], open_titles=["Submit problem set 3"])
    assert kept == []


def test_same_update_is_dropped_even_if_skipped_before():
    kept, _ = run([update(email="e2")], past=[dict(update(), status="skipped")])
    assert kept == []
    kept, _ = run([update(email="e2", due="2026-12-09")], past=[update()])
    assert len(kept) == 1  # a different change is new information


# ---------- Rule 3: one reply per thread ----------

def test_two_emails_of_one_thread_give_one_reply():
    kept, why = run([reply("e2", "t1"), reply("e1", "t1"), reply("e3", "t2", "Sam")])
    assert [p["email_id"] for p in kept] == ["e2", "e3"]  # newest first, as Gmail lists them


def test_newer_email_replaces_the_older_reply_card():
    first = FakeBot()
    asyncio.run(bot.send_session([reply("e1", "t1")], bot=first))
    old_id = next(m.id for m in first.sent if "Reply to Dana" in m.text)

    second = FakeBot()
    asyncio.run(bot.send_session([reply("e2", "t1")], bot=second))
    statuses = sorted(p["status"] for p in db.recent_proposals())
    assert statuses == ["expired", "pending"]
    assert any(e.id == old_id and "Replaced by a newer email" in e.text for e in second.edited)
    cards = [m.text for m in second.sent if "Reply to Dana" in m.text]
    assert len(cards) == 1  # only the new card is shown


# ---------- Rules 4 and 5: events ----------

def test_same_event_twice_is_dropped():
    kept, _ = run([event(email="e1"), event(title="Guest Lecture", email="e2")])
    assert len(kept) == 1


def test_deadline_that_is_already_a_todo_is_dropped():
    # Same email gave a to-do and a deadline → keep the to-do only.
    kept, why = run([todo("Register for case competition", "e1", due="2026-12-02"),
                     event("Case competition registration", "2026-12-02", "e1", kind="deadline")])
    assert [p["action"] for p in kept] == ["new"] and why == ["already a to-do"]
    # A Todoist task with a similar title due that same day also covers it.
    open_tasks = [{"content": "Drop class deadline", "due": {"date": "2026-12-04"}}]
    kept, _ = run([event("Drop class deadline", "2026-12-04", "e5", kind="deadline")], open_tasks=open_tasks)
    assert kept == []


def test_deadline_on_another_day_or_a_real_event_is_kept():
    open_tasks = [{"content": "Drop class deadline", "due": {"date": "2026-12-11"}}]
    kept, _ = run([event("Drop class deadline", "2026-12-04", "e5", kind="deadline"),
                   event("Guest lecture", "2026-12-03", "e6")], open_tasks=open_tasks)
    assert len(kept) == 2


def test_running_twice_proposes_nothing_new():
    """Run 1's proposals become run 2's past: the same batch is fully dropped."""
    batch = [todo("Send signed form", "e1"), reply("e2", "t2"), event(email="e3"),
             event("Last day to drop", "2026-12-04", "e4", kind="deadline")]
    kept, _ = run(batch)
    assert len(kept) == 4
    for p in kept:
        db.add_proposal(p, section=db.SECTION_OF_ACTION[p["action"]])
    kept, _ = run(batch, past=db.recent_proposals())
    assert kept == []
