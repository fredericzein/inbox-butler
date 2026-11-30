"""Safety net: the butler must NEVER send email, answer invitations or change existing events.

Google has no "drafts only" scope, so gmail.compose technically allows sending. This test
is what keeps that from ever happening: it fails if any forbidden call appears in the code.

Run:  uv run pytest
(M5 adds a second check that runs the approve functions against a fake Google service.)
"""

import re
from pathlib import Path

import pytest

from butler import google_auth

PROJECT_DIR = Path(__file__).resolve().parent.parent
CODE_DIRS = ["butler", "scripts"]

# (pattern, why it's forbidden). Patterns run on the whole file, so calls split over
# several lines (service.users()\n    .drafts().send(...)) are caught too.
FORBIDDEN = [
    (r"\.\s*send\s*\(", "a .send(...) call: Gmail messages.send / drafts.send"),
    (r"events\s*\(\s*\)\s*\.\s*(patch|update|move|delete)\s*\(",
     "changing, moving or deleting an existing calendar event"),
    (r"sendUpdates\s*=\s*['\"](?!none['\"])", "calendar sendUpdates other than \"none\" (emails people)"),
    (r"['\"]?attendees['\"]?\s*[:=]", "adding attendees to an event (sends invitations)"),
    (r"gmail\.send|gmail\.modify|['\"]https://mail\.google\.com/['\"]", "a Google scope that can send"),
]


def scan_text(text):
    """Return a list of (line number, reason) for every forbidden pattern in `text`."""
    hits = []
    for pattern, why in FORBIDDEN:
        for m in re.finditer(pattern, text):
            hits.append((text.count("\n", 0, m.start()) + 1, why))
    return hits


def code_files():
    for d in CODE_DIRS:
        yield from sorted((PROJECT_DIR / d).rglob("*.py"))


def test_no_forbidden_calls_in_code():
    problems = []
    for path in code_files():
        for line, why in scan_text(path.read_text()):
            problems.append(f"{path.relative_to(PROJECT_DIR)}:{line}  {why}")
    assert not problems, "Forbidden calls found:\n" + "\n".join(problems)


def test_scopes_are_exactly_the_agreed_ones():
    assert google_auth.SCOPES == [
        "https://www.googleapis.com/auth/gmail.readonly",
        "https://www.googleapis.com/auth/gmail.compose",
        "https://www.googleapis.com/auth/calendar.events",
    ]


# The scanner itself must catch these, or the test above would pass for the wrong reason.
@pytest.mark.parametrize("bad", [
    "service.users().drafts().send(userId='me', body={'id': d}).execute()",
    "service.users().messages().send(userId='me', body=msg)",
    "service.users()\n    .messages()\n    .send(userId='me', body=msg)",
    "service.events().patch(calendarId='primary', eventId=i, body=b)",
    "service.events().move(calendarId='primary', eventId=i, destination=x)",
    "service.events().insert(calendarId='primary', body=b, sendUpdates='all')",
    'body = {"summary": "x", "attendees": [{"email": "a@b.c"}]}',
    'SCOPES = ["https://www.googleapis.com/auth/gmail.send"]',
])
def test_scanner_catches_forbidden_calls(bad):
    assert scan_text(bad), f"scanner missed: {bad!r}"


@pytest.mark.parametrize("ok", [
    "await bot.send_message(chat_id, text)",
    "service.users().drafts().create(userId='me', body=b).execute()",
    "service.events().insert(calendarId='primary', body=b, sendUpdates='none')",
    "service.events().list(calendarId='primary')",
    'e.get("attendees", [])',
    "p.update({'id': 1})",
    'link = "https://mail.google.com/mail/u/0/#all/abc"',
])
def test_scanner_allows_safe_calls(ok):
    assert not scan_text(ok), f"false alarm on: {ok!r}"


# ---------- Runtime check: every approve path against a strict fake Google ----------
# The scan above reads the code; this runs it. The fake only knows a short list of safe
# methods: anything else (send, patch, update, move, delete, modify, trash...) fails the test.

import asyncio  # noqa: E402
import base64  # noqa: E402
from datetime import date  # noqa: E402

from butler import bot, calendar_client, db, gmail_client, replies, todoist_client  # noqa: E402
from tests.test_session import FakeBot, temp_db  # noqa: E402,F401  (temp_db: autouse fixture)

SAFE_METHODS = {"users", "threads", "messages", "drafts", "events", "getProfile",
                "get", "list", "create", "insert", "execute"}


class StrictGoogle:
    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        if name not in SAFE_METHODS:
            pytest.fail(f"Google method {name!r} is not allowed (only {sorted(SAFE_METHODS)})")
        if name == "execute":
            return self._execute

        def method(*args, **kwargs):
            self.calls.append((name, kwargs))
            if name == "insert":
                assert kwargs.get("sendUpdates") == "none", "events must not notify anyone"
                assert "attendees" not in kwargs.get("body", {}), "events must have no guests"
            return self
        return method

    def _execute(self, **kwargs):
        last = self.calls[-1][0]
        if last == "get":  # a thread with one message from someone else
            body = base64.urlsafe_b64encode(b"Does Thursday work?").decode()
            return {"messages": [{"id": "m1", "labelIds": ["INBOX"], "payload": {
                "mimeType": "text/plain", "body": {"data": body},
                "headers": [{"name": "From", "value": "Dana <dana@example.edu>"},
                            {"name": "Subject", "value": "Meeting"},
                            {"name": "Message-ID", "value": "<m1@example.edu>"}]}}]}
        return {"id": "new-id"}


def _stored(p, section):
    pid = db.add_proposal(p, section=section)
    db.mark_shown(pid, 1, date.today())
    return db.get_proposal(pid)


def test_every_approve_path_only_uses_safe_google_methods(monkeypatch):
    google = StrictGoogle()
    monkeypatch.setattr(gmail_client, "get_service", lambda: google)
    monkeypatch.setattr(calendar_client, "get_service", lambda: google)
    monkeypatch.setattr(replies, "write_body", lambda thread, p: "Thursday works.")
    monkeypatch.setattr(todoist_client, "create_task", lambda **kw: {"id": "T1", "due": None})
    monkeypatch.setattr(todoist_client, "update_task", lambda *a, **kw: {"id": "T1"})
    common = {"email_id": "e1", "thread_id": "t1", "task_id": None, "changes": {}, "before": None,
              "due_date": None, "reason": "r", "confidence": 0.9, "email_from": "Dana",
              "email_link": "https://mail.google.com/mail/u/0/#all/t1"}
    fb = FakeBot()

    reply = _stored(dict(common, action="reply", title="Reply to Dana", to_name="Dana"), "reply")
    asyncio.run(bot.approve_reply(fb, reply))
    event = _stored(dict(common, action="event", kind="rsvp", title="Party", date="2030-01-05",
                         start_time="19:00", end_time="22:00", location=None, rsvp_by="2030-01-01",
                         conflicts=[], email_id="e2"), "event")
    asyncio.run(bot.approve_event(fb, event))
    todo = _stored(dict(common, action="new", title="Pay bill", email_id="e3"), "todo")
    db.move_status(todo["id"], ["pending"], "awaiting_date")
    asyncio.run(bot.create_task(fb, db.get_proposal(todo["id"]), due_date="2030-01-02"))

    follow = _stored(dict(common, action="followup", title="Follow up with Dana", to_name="Dana",
                          sent_on="2030-01-01", email_id="e4"), "followup")
    asyncio.run(bot.approve_followup(fb, follow))  # reads the thread (Dana answered): no task

    used = [name for name, _ in google.calls]
    assert "create" in used and "insert" in used  # the draft and the event really happened
    assert {db.get_proposal(i)["status"] for i in (reply["id"], event["id"], todo["id"])} == {"approved"}
    assert db.get_proposal(follow["id"])["status"] == "skipped"  # the fake thread's newest is theirs
