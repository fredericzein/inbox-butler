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
