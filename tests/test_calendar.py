"""Calendar (M4): event validation, duplicates and conflicts, adding events, the Approve flow.

No LLM, no real Calendar/Todoist/Telegram: everything external is faked.
Run:  uv run pytest
"""

import asyncio
import json
from datetime import date, datetime, timedelta

import pytest

from butler import bot, calendar_client, db, dedup, extractor, pipeline, todoist_client
from butler.calendar_client import TIMEZONE
from tests.test_session import FakeBot, temp_db  # noqa: F401  (temp_db is an autouse fixture)

TODAY = date(2026, 11, 29)
EMAIL = {"id": "e1", "thread_id": "t1", "from": "Jules Martin <jules@example.com>"}


def model_event(**fields):
    item = {"kind": "event", "title": "Guest lecture", "date": "2026-12-03", "start_time": "16:00",
            "end_time": "17:30", "location": "E51-345", "rsvp_by": None,
            "summary": "Guest lecture by Dr. Lin", "confidence": 0.9}
    item.update(fields)
    return item


def validate(*items):
    return extractor._validate_events({"events": list(items)}, EMAIL, today=TODAY)


# ---------- Validation: fixed in code, not trusted ----------

def test_event_is_kept_with_our_ids():
    [p] = validate(model_event())
    assert p["action"] == "event" and p["email_id"] == "e1" and p["thread_id"] == "t1"
    assert (p["start_time"], p["end_time"]) == ("16:00", "17:30")
    assert p["email_from"] == "Jules Martin"


def test_past_events_are_dropped():
    assert validate(model_event(date="2026-11-28")) == []


@pytest.mark.parametrize("start, end, expected", [
    ("16:00", None, ("16:00", "17:00")),     # no end → +1 hour
    ("16:00", "15:00", ("16:00", "17:00")),  # end before start → +1 hour
    ("23:30", None, ("23:30", "23:59")),     # never past midnight
    ("4pm", "5pm", (None, None)),            # unreadable time → all-day
    (None, "17:00", (None, None)),           # no start → all-day
])
def test_times_are_fixed(start, end, expected):
    [p] = validate(model_event(start_time=start, end_time=end))
    assert (p["start_time"], p["end_time"]) == expected


def test_deadline_is_all_day_and_rsvp_by_only_for_rsvps():
    [d] = validate(model_event(kind="deadline", rsvp_by="2026-12-01"))
    assert d["start_time"] is None and d["rsvp_by"] is None
    [r] = validate(model_event(kind="rsvp", rsvp_by="2026-12-01"))
    assert r["rsvp_by"] == "2026-12-01"


def test_bad_event_raises_so_the_email_is_retried():
    with pytest.raises(extractor.ExtractionError):
        validate(model_event(date="next Thursday"))


# ---------- Duplicates and conflicts against my calendar ----------

def cal_event(title, start=None, end=None, day="2026-12-03"):
    d = date.fromisoformat(day)
    if start is None:
        return {"title": title, "all_day": True, "start": d, "end": d + timedelta(days=1)}
    at = lambda hhmm: datetime.combine(d, datetime.strptime(hhmm, "%H:%M").time(), tzinfo=TIMEZONE)
    return {"title": title, "all_day": False, "start": at(start), "end": at(end)}


def proposal(**fields):
    [p] = validate(model_event(**fields))
    return p


def test_event_already_on_calendar_is_dropped():
    kept, already = pipeline.check_calendar([proposal()], events_on=lambda d: [cal_event("Guest Lecture", "16:00", "17:30")])
    assert kept == [] and "already on your calendar" in already[0][1]


def test_overlap_is_flagged_but_kept():
    mine = [cal_event("Team meeting", "17:00", "18:00"), cal_event("Lunch", "12:00", "13:00"),
            cal_event("Holiday")]  # all-day events never count as conflicts
    kept, already = pipeline.check_calendar([proposal()], events_on=lambda d: mine)
    assert already == [] and kept[0]["conflicts"] == ["Team meeting 17:00–18:00"]


def test_calendar_unreadable_keeps_event_with_a_note():
    def broken(d):
        raise RuntimeError("offline")
    kept, _ = pipeline.check_calendar([proposal()], events_on=broken)
    assert kept[0]["conflicts"] == ["(couldn't check your calendar)"]


def test_other_proposals_pass_through_untouched():
    todo = {"action": "new", "title": "Pay bill"}
    kept, _ = pipeline.check_calendar([todo], events_on=lambda d: pytest.fail("no lookup needed"))
    assert kept == [todo]


def test_same_event_is_never_proposed_twice():
    past = [proposal()]
    later = dict(proposal(date="2026-12-10"), email_id="e2")
    kept, dropped = dedup.remove_duplicates([proposal(), later], [], past)
    assert [p["date"] for p in kept] == ["2026-12-10"] and len(dropped) == 1


# ---------- Adding to the calendar: no guests, no notifications, never a change ----------

class RecordingCalendar:
    def __init__(self):
        self.calls = []

    def events(self):
        return self

    def insert(self, **kwargs):
        self.calls.append(("insert", kwargs))
        return self

    def execute(self):
        return {"id": "ev1"}

    def __getattr__(self, name):  # patch / update / move / delete would land here
        pytest.fail(f"calendar method {name!r} must never be used")


def test_add_event_timed():
    cal = RecordingCalendar()
    assert calendar_client.add_event(proposal(), service=cal) == "ev1"
    [(_, kw)] = cal.calls
    assert kw["calendarId"] == "primary" and kw["sendUpdates"] == "none"
    body = kw["body"]
    assert "attendees" not in body
    assert body["start"] == {"dateTime": "2026-12-03T16:00:00-05:00", "timeZone": "America/New_York"}
    assert body["location"] == "E51-345" and "#all/t1" in body["description"]


def test_add_event_all_day_deadline():
    cal = RecordingCalendar()
    calendar_client.add_event(proposal(kind="deadline", title="Last day to drop"), service=cal)
    body = cal.calls[0][1]["body"]
    assert body["summary"] == "Deadline: Last day to drop"
    assert body["start"] == {"date": "2026-12-03"} and body["end"] == {"date": "2026-12-04"}


# ---------- The bot: card, section and Approve ----------

def stored(p):
    pid = db.add_proposal(p, section="event")
    db.mark_shown(pid, 77, date.today())
    return db.get_proposal(pid)


def test_card_shows_time_place_rsvp_and_conflicts():
    p = proposal(kind="rsvp", rsvp_by="2026-12-01")
    p["conflicts"] = ["Team meeting 17:00–18:00"]
    text = bot.render_proposal(p)
    assert "Thu 3 Dec, 16:00–17:30 · E51-345" in text
    assert "RSVP by Tue 1 Dec" in text and "⚠️ Conflicts with Team meeting 17:00–18:00" in text


def test_events_go_to_the_calendar_section():
    fb = FakeBot()
    asyncio.run(bot.send_session([proposal(date=(date.today() + timedelta(days=3)).isoformat())], bot=fb))
    texts = fb.texts()
    assert texts[0].startswith("<b>1/4 📝 To-dos</b> · nothing new")
    assert any(t.startswith("<b>3/4 📅 Calendar</b> · 1") for t in texts)
    assert fb.next_button().endswith(":event")


def test_approve_event_adds_it_without_a_task(monkeypatch):
    added = []
    monkeypatch.setattr(calendar_client, "add_event", lambda p: added.append(p["title"]) or "ev1")
    monkeypatch.setattr(todoist_client, "create_task", lambda **kw: pytest.fail("events get no task"))
    p = stored(proposal())
    fb = FakeBot()
    asyncio.run(bot.approve_event(fb, p))
    asyncio.run(bot.approve_event(fb, db.get_proposal(p["id"])))  # double tap
    assert added == ["Guest lecture"] and "Added to calendar ✅" in fb.edited[-1].text


def test_approve_rsvp_also_adds_rsvp_task(monkeypatch):
    tasks = []
    monkeypatch.setattr(calendar_client, "add_event", lambda p: "ev1")
    monkeypatch.setattr(todoist_client, "create_task", lambda **kw: tasks.append(kw) or {"id": "T1"})
    p = stored(proposal(kind="rsvp", title="Housewarming", rsvp_by="2026-12-01"))
    asyncio.run(bot.approve_event(FakeBot(), p))
    assert tasks[0]["content"] == "RSVP to Housewarming" and tasks[0]["due_date"] == "2026-12-01"
    assert "#all/t1" in tasks[0]["description"]


def test_failed_insert_goes_back_to_pending(monkeypatch):
    def broken(p):
        raise RuntimeError("calendar down")
    monkeypatch.setattr(calendar_client, "add_event", broken)
    p = stored(proposal())
    fb = FakeBot()
    asyncio.run(bot.approve_event(fb, p))
    assert db.get_proposal(p["id"])["status"] == "pending" and fb.edited[-1].markup is not None


def test_conflicts_survive_the_database():
    p = proposal()
    p["conflicts"] = ["Team meeting 17:00–18:00"]
    assert stored(p)["conflicts"] == ["Team meeting 17:00–18:00"]
    assert json.dumps(stored(p))  # still plain JSON
