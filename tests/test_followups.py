"""Follow-ups (M7): which sent emails become a "Follow up with X" card, and what Add task does.

Gmail and Parley are faked; a temporary database; nothing real is touched.
Run:  uv run pytest
"""

import asyncio
from datetime import date, datetime, timedelta

import pytest

from butler import bot, db, dedup, followups, gmail_client, todoist_client
from tests.test_session import FakeBot, FakeQuery, temp_db  # noqa: F401  (temp_db: autouse fixture)

NOW = datetime(2026, 11, 30, 8, 0)


def ms(days_ago):
    return int((NOW - timedelta(days=days_ago)).timestamp() * 1000)


def msg(mid, days_ago, mine, to="Dana <dana@example.edu>", labels=None):
    return {"id": mid, "labels": labels or (["SENT"] if mine else ["INBOX"]),
            "from": "Me <me@example.com>" if mine else "Dana <dana@example.edu>",
            "to": to if mine else "Me <me@example.com>", "cc": "",
            "internal_date": ms(days_ago), "date": "", "body": "(not shown)"}


@pytest.fixture(autouse=True)
def me(monkeypatch):
    monkeypatch.setenv("MY_EMAIL", "me@example.com")
    monkeypatch.setenv("MY_NAME", "Test Person")


# ---------- Which threads are candidates (code, no LLM) ----------

@pytest.mark.parametrize("thread, why", [
    ([msg("a", 5, mine=True)], None),                                         # waiting 5 days
    ([msg("a", 6, mine=True), msg("b", 4, mine=False)], "they answered"),
    ([msg("a", 1, mine=True)], "sent less than 3 days ago"),
    ([msg("a", 5, mine=True, to="Me <me@example.com>")], "no person to answer it"),
    ([msg("a", 5, mine=True, to="no-reply@shop.example")], "no person to answer it"),
    # an unsent draft of mine after their answer doesn't make it "mine": they answered
    ([msg("a", 6, mine=True), msg("b", 4, mine=False), msg("d", 1, mine=True, labels=["DRAFT"])],
     "they answered"),
])
def test_not_a_candidate(thread, why):
    assert followups.not_a_candidate(thread, NOW) == why


# ---------- The whole search, with fake Gmail and a fake Parley ----------

@pytest.fixture
def gmail(monkeypatch):
    """threads: thread_id -> list of messages. Parley's answers: thread_id -> (yes?, name, summary, conf)."""
    g = {"threads": {}, "answers": {}, "asked": []}
    monkeypatch.setattr(gmail_client, "sent_messages", lambda svc, after, before: [
        (t[-1]["id"] if t[-1]["labels"] == ["SENT"] else t[0]["id"], tid) for tid, t in g["threads"].items()])
    monkeypatch.setattr(gmail_client, "get_thread", lambda svc, tid: g["threads"][tid])

    def fake_parley(thread, days, client=None):
        tid = next(k for k, v in g["threads"].items() if v is thread)
        g["asked"].append(tid)
        return g["answers"].get(tid, (False, "", "", 0.9))
    monkeypatch.setattr(followups, "ask_parley", fake_parley)
    return g


def find(remember=True):
    return followups.find_followups(service=object(), now=NOW, remember=remember)


def test_unanswered_question_becomes_a_followup(gmail):
    gmail["threads"]["t1"] = [msg("m1", 5, mine=True)]
    gmail["answers"]["t1"] = (True, "Dana", "her answer on the Friday room booking", 0.9)
    [p] = find()
    assert p["action"] == "followup" and p["title"] == "Follow up with Dana"
    assert p["email_id"] == "m1" and p["thread_id"] == "t1"
    assert p["email_link"] == "https://mail.google.com/mail/u/0/#all/t1"
    assert p["sent_on"] == (NOW - timedelta(days=5)).date().isoformat()
    assert "body" not in p and "subject" not in p     # privacy: nothing from the email itself


def test_a_no_is_remembered_and_never_asked_again(gmail):
    gmail["threads"]["t1"] = [msg("m1", 5, mine=True)]            # Parley says: no follow-up
    assert find() == [] and gmail["asked"] == ["t1"]
    assert find() == [] and gmail["asked"] == ["t1"]               # not asked a second time


def test_dry_run_remembers_nothing(gmail):
    gmail["threads"]["t1"] = [msg("m1", 5, mine=True)]
    find(remember=False)
    find(remember=False)
    assert gmail["asked"] == ["t1", "t1"] and db.processed_ids(["m1"]) == set()


def test_low_confidence_yes_is_a_no(gmail):
    gmail["threads"]["t1"] = [msg("m1", 5, mine=True)]
    gmail["answers"]["t1"] = (True, "Dana", "maybe something", 0.4)
    assert find() == []


def test_already_proposed_is_not_asked_again(gmail):
    gmail["threads"]["t1"] = [msg("m1", 5, mine=True)]
    gmail["answers"]["t1"] = (True, "Dana", "her answer", 0.9)
    [p] = find()
    db.add_proposal(p, section="followup")                          # the session saved it
    assert find() == [] and gmail["asked"] == ["t1"]


def test_at_most_max_checks_parley_calls(gmail):
    for i in range(followups.MAX_CHECKS + 5):
        gmail["threads"][f"t{i}"] = [msg(f"m{i}", 5, mine=True)]
    find()
    assert len(gmail["asked"]) == followups.MAX_CHECKS
    find()                                                          # the rest are looked at next time
    assert len(gmail["asked"]) == followups.MAX_CHECKS + 5


# ---------- Never twice ----------

def followup(email="m1", name="Dana"):
    return {"action": "followup", "email_id": email, "thread_id": "t1", "task_id": None,
            "title": f"Follow up with {name}", "to_name": name, "sent_on": "2026-11-25",
            "due_date": None, "changes": {}, "before": None, "reason": "her answer",
            "confidence": 0.9, "email_link": "https://mail.google.com/mail/u/0/#all/t1", "email_from": name}


def test_dedup_drops_followup_already_in_todoist_or_proposed():
    kept, dropped = dedup.remove_duplicates([followup()], ["Follow up with Dana"], [])
    assert kept == [] and "already in Todoist" in dropped[0][1]
    past = [dict(followup(), section="followup")]
    kept, dropped = dedup.remove_duplicates([followup()], [], past)
    assert kept == []
    kept, _ = dedup.remove_duplicates([followup(email="m2", name="Sam")], ["Follow up with Dana"], past)
    assert len(kept) == 1


# ---------- In the session, and the Add task button ----------

def test_followups_are_section_four():
    fb = FakeBot()
    asyncio.run(bot.send_session([followup()], bot=fb))
    texts = fb.texts()
    assert any(t.startswith("<b>4/4 🔔 Follow-ups</b> · 1") for t in texts)
    card = next(m for m in fb.sent if "Follow up with Dana" in m.text)
    assert card.markup.inline_keyboard[0][0].callback_data.startswith("fol:")
    assert "You wrote on Wed 25 Nov" in card.text


@pytest.fixture
def todoist(monkeypatch):
    created = []
    monkeypatch.setattr(todoist_client, "create_task",
                        lambda **kw: created.append(kw) or {"id": f"T{len(created)}"})
    monkeypatch.setattr(gmail_client, "get_service", lambda: None)
    return created


def shown_followup():
    asyncio.run(bot.send_session([followup()], bot=FakeBot()))
    return next(p for p in db.open_items("followup", date.today()))


def test_add_task_creates_one_followup_task(todoist, monkeypatch):
    monkeypatch.setattr(followups, "still_waiting", lambda svc, tid: True)
    p = shown_followup()
    fb = FakeBot()
    asyncio.run(bot.approve_followup(fb, p))
    asyncio.run(bot.approve_followup(fb, p))                         # double tap: no second task
    assert len(todoist) == 1
    assert todoist[0]["content"] == "Follow up with Dana"
    assert p["email_link"] in todoist[0]["description"]
    assert todoist[0]["due_date"] == date.today().isoformat()
    assert db.get_proposal(p["id"])["status"] == "approved"


def test_no_task_if_they_answered_meanwhile(todoist, monkeypatch):
    monkeypatch.setattr(followups, "still_waiting", lambda svc, tid: False)
    p = shown_followup()
    fb = FakeBot()
    asyncio.run(bot.approve_followup(fb, p))
    assert todoist == [] and db.get_proposal(p["id"])["status"] == "skipped"
    assert "They already answered" in fb.edited[-1].text


def test_still_waiting_ignores_drafts(monkeypatch):
    monkeypatch.setattr(gmail_client, "thread_labels", lambda svc, tid: [["SENT"], ["INBOX"], ["DRAFT"]])
    assert followups.still_waiting(None, "t1") is False
    monkeypatch.setattr(gmail_client, "thread_labels", lambda svc, tid: [["INBOX"], ["SENT"], ["DRAFT"]])
    assert followups.still_waiting(None, "t1") is True
