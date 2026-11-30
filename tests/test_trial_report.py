"""The trial report (scripts/trial_report.py): a whole session played through the real bot code,
then checked. Todoist, Gmail and Calendar are faked; nothing real is touched.

Run:  uv run pytest
"""

import asyncio
import importlib.util
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

from butler import bot, calendar_client, db, followups, gmail_client, replies, todoist_client
from tests.test_session import FakeBot, FakeQuery, temp_db  # noqa: F401  (temp_db: autouse fixture)

spec = importlib.util.spec_from_file_location(
    "trial_report", Path(__file__).resolve().parent.parent / "scripts" / "trial_report.py")
report = importlib.util.module_from_spec(spec)
spec.loader.exec_module(report)

TODAY = date.today()
DAY = (TODAY + timedelta(days=3)).isoformat()


def base(email, **fields):
    p = {"email_id": email, "thread_id": "t" + email, "task_id": None, "changes": {}, "before": None,
         "due_date": None, "reason": "why", "confidence": 0.9, "email_from": "Someone",
         "email_link": f"https://mail.google.com/mail/u/0/#all/t{email}"}
    p.update(fields)
    return p


@pytest.fixture
def world(monkeypatch):
    """Fake outside world: what Todoist / Gmail / Calendar would answer."""
    w = {"tasks": {}, "drafts": {}, "events": {}}
    monkeypatch.setattr(todoist_client, "create_task", lambda **kw: w["tasks"].setdefault(
        f"T{len(w['tasks'])}", {"id": f"T{len(w['tasks'])}", "description": kw["description"],
                                "due": {"date": kw.get("due_date")} if kw.get("due_date") else None}))
    monkeypatch.setattr(todoist_client, "get_task", lambda tid: w["tasks"].get(tid))
    monkeypatch.setattr(replies, "draft_reply", lambda p: w["drafts"].setdefault("D1", p["thread_id"]) and "D1")
    monkeypatch.setattr(calendar_client, "add_event", lambda p: w["events"].setdefault(
        "E1", {"title": p["title"], "has_guests": False, "description": "",
               "start": {"dateTime": calendar_client.proposal_times(p)[0].isoformat()},
               "end": {"dateTime": calendar_client.proposal_times(p)[1].isoformat()}}) and "E1")
    monkeypatch.setattr(calendar_client, "get_event", lambda eid, service=None: w["events"].get(eid))
    monkeypatch.setattr(gmail_client, "get_service", lambda: None)
    monkeypatch.setattr(calendar_client, "get_service", lambda: None)
    monkeypatch.setattr(gmail_client, "draft_thread", lambda svc, did: w["drafts"].get(did))
    monkeypatch.setattr(gmail_client, "thread_labels", lambda svc, tid: [["INBOX"]])
    monkeypatch.setattr(gmail_client, "count_sent_since", lambda svc, since: 0)
    monkeypatch.setattr(followups, "still_waiting", lambda svc, tid: True)
    return w


def play_morning():
    """A /morning with a to-do, a skipped to-do, a reply and an event; all tapped, then Next x3."""
    fb = FakeBot()
    started = datetime.now() - timedelta(minutes=4)
    proposals = [base("e1", action="new", title="Send signed form"),
                 base("e2", action="new", title="Read newsletter"),
                 base("e3", action="reply", title="Reply to Dana", to_name="Dana"),
                 base("e4", action="event", kind="event", title="Guest lecture", date=DAY,
                      start_time="16:00", end_time="17:30", location=None, rsvp_by=None, conflicts=[]),
                 base("e5", action="followup", title="Follow up with Sam", to_name="Sam", sent_on="2026-11-25")]
    asyncio.run(bot.send_session(proposals, bot=fb, kind="morning", started_at=started))
    session = db.sessions_on(TODAY)[-1]

    def shown(title):  # look it up when it's on screen: replies/events appear after Next
        return next(p for p in db.session_items(session["id"]) if p["title"] == title)

    # Taps: Add + date, Skip, Next, Approve, Next, Add to calendar, Next, Add task, Finish.
    db.move_status(shown("Send signed form")["id"], ["pending"], "awaiting_date")
    asyncio.run(bot.create_task(fb, shown("Send signed form"), due_date=DAY))
    db.move_status(shown("Read newsletter")["id"], ["pending"], "skipped")
    asyncio.run(bot.on_next(FakeQuery(), fb, session["id"], "todo"))
    asyncio.run(bot.approve_reply(fb, shown("Reply to Dana")))
    asyncio.run(bot.on_next(FakeQuery(), fb, session["id"], "reply"))
    asyncio.run(bot.approve_event(fb, shown("Guest lecture")))
    asyncio.run(bot.on_next(FakeQuery(), fb, session["id"], "event"))
    asyncio.run(bot.approve_followup(fb, shown("Follow up with Sam")))
    asyncio.run(bot.on_next(FakeQuery(), fb, session["id"], "followup"))
    return session


def test_full_session_report(world):
    play_morning()
    session, items, checks, dups, block = report.build(TODAY, 1)
    assert db.get_session(session["id"])["finished_at"]           # "That's all for today" recorded
    assert "in order: yes" in block and "stopped at" not in block
    assert "| To-dos     |        2 | ? |        1 |              1/1 |" in block
    assert "| Replies    |        1 | ? |        1 |              1/1 |" in block
    assert "| Calendar   |        1 | ? |        1 |              1/1 |" in block
    assert "Minutes from `/morning` to the last tap: 4" in block
    assert "draft in the right thread + Send-reply task" in block
    assert "event at the right time, no guests" in block
    assert "| Follow-ups |        1 | ? |        1 |              1/1 |" in block
    assert "follow-up task with thread link" in block
    # Privacy: the log block holds no titles or names.
    assert "Signed form" not in block and "Dana" not in block and "Guest lecture" not in block and "Sam" not in block


def test_draft_in_wrong_thread_is_flagged(world):
    play_morning()
    world["drafts"]["D1"] = "some-other-thread"
    *_, block = report.build(TODAY, 1)
    assert "| Replies    |        1 | ? |        1 |              0/1 |" in block
    assert "✗ draft in the WRONG thread" in block


def test_event_at_wrong_time_is_flagged(world):
    play_morning()
    world["events"]["E1"]["start"] = {"dateTime": f"{DAY}T09:00:00-05:00"}
    *_, block = report.build(TODAY, 1)
    assert "✗ WRONG time" in block


def test_write_block_fills_only_that_morning():
    template = ("# Log\n\n## Morning 1: ___ (date)\n- old\n\n## Morning 2: ___ (date)\n- keep\n\n---\n\n## Result\n")
    out = report.write_block(template, 1, "## Morning 1: Mon 30 Nov 2026\n- new\n")
    assert "- new" in out and "- old" not in out
    assert "## Morning 2: ___ (date)\n- keep" in out and "## Result" in out
    out = report.write_block(out, 2, "## Morning 2: Tue 1 Dec 2026\n- done\n")
    assert "- keep" not in out and out.index("Morning 2: Tue") < out.index("---")
