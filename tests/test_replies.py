"""Replies (M3): code filters, reply headers, the Approve flow, and "a draft is never sent".

No LLM, no real Gmail/Todoist/Telegram: everything external is faked.
Run:  uv run pytest
"""

import asyncio
import base64
import email

import pytest

from butler import bot, db, dedup, extractor, gmail_client, replies, todoist_client
from tests.test_session import FakeBot, temp_db  # noqa: F401  (temp_db is an autouse fixture)

ORIGINAL = {
    "id": "m2", "labels": ["INBOX"], "from": "Dana Whitlock <dana@example.edu>", "reply_to": "",
    "subject": "Advising meeting", "date": "Mon, 16 Nov 2026 09:12:00 -0500",
    "message_id": "<abc@example.edu>", "references": "<first@example.edu>", "body": "Thursday 3pm?",
}
MINE = dict(ORIGINAL, id="m3", labels=["SENT"], from_="me")


# ---------- Headers that keep the draft in the same Gmail conversation ----------

@pytest.mark.parametrize("subject, expected", [
    ("Advising meeting", "Re: Advising meeting"),
    ("Re: Advising meeting", "Re: Advising meeting"),
    ("RE: Advising meeting", "RE: Advising meeting"),
    ("", "Re:"),
])
def test_reply_subject(subject, expected):
    assert replies.reply_subject(subject) == expected


def test_build_reply_threads_correctly():
    msg = replies.build_reply(ORIGINAL, "Thursday works.")
    assert msg["To"] == "Dana Whitlock <dana@example.edu>"
    assert msg["Subject"] == "Re: Advising meeting"
    assert msg["In-Reply-To"] == "<abc@example.edu>"
    assert msg["References"] == "<first@example.edu> <abc@example.edu>"
    assert msg["From"] is None  # Gmail fills in my address


def test_reply_to_header_wins():
    msg = replies.build_reply(dict(ORIGINAL, reply_to="team@example.edu"), "x")
    assert msg["To"] == "team@example.edu"


def test_message_to_answer_skips_mine_and_detects_answered():
    other = dict(ORIGINAL, id="m1")
    assert replies.message_to_answer([other, dict(ORIGINAL, labels=["DRAFT"])])["id"] == "m1"
    with pytest.raises(replies.AlreadyAnswered):
        replies.message_to_answer([ORIGINAL, MINE])


# ---------- Code filters: which emails can never get a reply ----------

@pytest.mark.parametrize("fields, reason", [
    ({"from": "Dana <dana@example.edu>"}, None),
    ({"from": "Club <club@example.com>", "list_unsubscribe": True}, "mailing list"),
    ({"from": "Shop <no-reply@shop.example>"}, "automated sender"),
    ({"from": "X <notifications+abc@service.example>"}, "automated sender"),
    ({"from": "Jonas <jonas@example.com>", "answered": True}, "already answered"),
])
def test_reply_block_reason(fields, reason):
    assert extractor.reply_block_reason(fields) == reason


def test_no_reply_to_myself(monkeypatch):
    monkeypatch.setenv("MY_NAME", "Test Person")
    monkeypatch.setenv("MY_EMAIL", "me@example.com")
    assert extractor.reply_block_reason({"from": "Test Person <someone@school.example.edu>"}) == "sent by me"
    assert extractor.reply_block_reason({"from": "me@example.com"}) == "sent by me"
    assert extractor.reply_block_reason({"from": "Dana <dana@example.edu>"}) is None


def _email(**extra):
    return dict({"id": "e1", "thread_id": "t1", "from": "Dana Whitlock <dana@example.edu>"}, **extra)


def test_validate_keeps_one_reply_and_drops_blocked_ones():
    data = {"items": [], "events": [], "replies": [
        {"email_id": "x", "to_name": "Dana", "summary": "Confirm Thursday 3pm", "confidence": 0.9},
        {"email_id": "x", "to_name": "Dana", "summary": "Second one", "confidence": 0.9},
    ]}
    import json
    out = extractor.validate(json.dumps(data), _email(), {})
    assert len(out) == 1
    r = out[0]
    assert r["action"] == "reply" and r["thread_id"] == "t1" and r["email_id"] == "e1"
    assert r["email_from"] == "Dana Whitlock" and r["reason"] == "Confirm Thursday 3pm"
    assert extractor.validate(json.dumps(data), _email(list_unsubscribe=True), {}) == []


def test_dedup_one_reply_per_thread():
    r = {"action": "reply", "title": "Reply to Dana", "email_id": "e1", "thread_id": "t1"}
    other_thread = dict(r, title="Reply to Sam", email_id="e2", thread_id="t2")
    same_thread_older = dict(r, email_id="e0")
    kept, dropped = dedup.remove_duplicates([r, other_thread, same_thread_older], [], [])
    assert [k["email_id"] for k in kept] == ["e1", "e2"] and len(dropped) == 1


# ---------- The Approve flow in the bot ----------

def reply_proposal():
    return {"action": "reply", "email_id": "e1", "thread_id": "t1", "task_id": None,
            "title": "Reply to Dana", "to_name": "Dana", "due_date": None, "changes": {},
            "before": None, "reason": "Confirm Thursday 3pm", "confidence": 0.9,
            "email_link": "https://mail.google.com/mail/u/0/#all/t1", "email_from": "Dana Whitlock"}


def stored_reply():
    pid = db.add_proposal(reply_proposal(), section="reply")
    db.mark_shown(pid, 55, __import__("datetime").date.today())
    return db.get_proposal(pid)


def test_approve_creates_draft_then_task(monkeypatch):
    calls = []
    monkeypatch.setattr(replies, "draft_reply", lambda p: calls.append(("draft", p["thread_id"])) or "d1")
    monkeypatch.setattr(todoist_client, "create_task",
                        lambda **kw: calls.append(("task", kw["content"], kw["description"])) or {"id": "T9"})
    p = stored_reply()
    fb = FakeBot()
    asyncio.run(bot.approve_reply(fb, p))
    assert calls[0] == ("draft", "t1")
    assert calls[1][1] == "Send reply to Dana" and "#all/t1" in calls[1][2]
    assert db.get_proposal(p["id"])["status"] == "approved"
    assert "Draft saved ✅" in fb.edited[-1].text
    asyncio.run(bot.approve_reply(fb, db.get_proposal(p["id"])))  # double tap: nothing new
    assert len(calls) == 2


def test_approve_when_already_answered(monkeypatch):
    def answered(p):
        raise replies.AlreadyAnswered()
    monkeypatch.setattr(replies, "draft_reply", answered)
    p = stored_reply()
    asyncio.run(bot.approve_reply(FakeBot(), p))
    assert db.get_proposal(p["id"])["status"] == "skipped"


def test_failed_draft_goes_back_to_pending_and_creates_no_task(monkeypatch):
    def broken(p):
        raise replies.DraftError("empty draft")
    monkeypatch.setattr(replies, "draft_reply", broken)
    monkeypatch.setattr(todoist_client, "create_task", lambda **kw: pytest.fail("no task without a draft"))
    p = stored_reply()
    fb = FakeBot()
    asyncio.run(bot.approve_reply(fb, p))
    assert db.get_proposal(p["id"])["status"] == "pending"
    assert fb.edited[-1].markup is not None  # the buttons are back


# ---------- A draft is created, never sent ----------

class RecordingGmail:
    """Fake Gmail service: records every method called and fails the test on any send."""

    def __init__(self, thread):
        self.calls, self.thread = [], thread

    def __getattr__(self, name):
        if name == "send":
            pytest.fail("a send endpoint was called")
        self.calls.append(name)
        return lambda *a, **kw: self._result(name, kw)

    def _result(self, name, kw):
        self.last_kwargs = kw if name in ("create", "get") else getattr(self, "last_kwargs", {})
        return self

    def execute(self, **kwargs):
        if self.calls[-2:] == ["threads", "get"]:
            return {"messages": self.thread}
        if self.calls[-2:] == ["drafts", "create"]:
            return {"id": "draft-1"}
        return {}


def test_draft_reply_only_creates_a_draft_in_the_thread(monkeypatch):
    raw_thread = [{
        "id": "m2", "threadId": "t1", "labelIds": ["INBOX"],
        "payload": {"mimeType": "text/plain", "body": {"data": base64.urlsafe_b64encode(b"Thursday?").decode()},
                    "headers": [{"name": "From", "value": "Dana <dana@example.edu>"},
                                {"name": "Subject", "value": "Advising meeting"},
                                {"name": "Message-ID", "value": "<abc@example.edu>"}]},
    }]
    service = RecordingGmail(raw_thread)
    monkeypatch.setattr(replies, "write_body", lambda thread, p: "Thursday works, see you then.")
    assert replies.draft_reply(reply_proposal(), service=service) == "draft-1"
    assert "send" not in service.calls and "drafts" in service.calls
    sent_body = service.last_kwargs["body"]
    assert sent_body["message"]["threadId"] == "t1"
    mime = email.message_from_bytes(base64.urlsafe_b64decode(sent_body["message"]["raw"]))
    assert mime["In-Reply-To"] == "<abc@example.edu>" and mime["Subject"] == "Re: Advising meeting"


def test_gmail_client_has_no_send_function():
    assert not [name for name in dir(gmail_client) if "send" in name.lower()]


# ---------- Fetching: every page is read, mailing lists skip the thread check ----------

class PagedGmail:
    """Fake Gmail with 7 matching emails, served 3 per page."""

    def __init__(self):
        self.thread_checks, self.retries = 0, set()
        self._next = None

    def users(self):
        return self

    def messages(self):
        return self

    def threads(self):
        self.thread_checks += 1
        return self

    def getProfile(self, **kw):
        self._next = {"emailAddress": "me@example.com"}
        return self

    def list(self, pageToken=None, **kw):
        start = int(pageToken or 0)
        page = [{"id": f"m{i}"} for i in range(start, min(start + 3, 7))]
        self._next = {"messages": page, **({"nextPageToken": str(start + 3)} if start + 3 < 7 else {})}
        return self

    def get(self, id=None, **kw):
        if "format" in kw and kw["format"] == "minimal":
            self._next = {"messages": [{"labelIds": ["INBOX"]}]}
        else:
            headers = [{"name": "From", "value": "A <a@example.com>"}]
            if id in ("m0", "m1"):  # two newsletters
                headers.append({"name": "List-Unsubscribe", "value": "<mailto:x@example.com>"})
            self._next = {"id": id, "threadId": "t" + id, "headers": headers,
                          "payload": {"headers": headers}}
        return self

    def execute(self, num_retries=0):
        self.retries.add(num_retries)
        return self._next


def test_fetch_reads_every_page_and_retries():
    fake = PagedGmail()
    monkey_reset = gmail_client._my_address
    gmail_client._my_address = None
    try:
        emails = gmail_client.list_full(fake, query="q", max_results=300)
    finally:
        gmail_client._my_address = monkey_reset
    assert [e["id"] for e in emails] == [f"m{i}" for i in range(7)]  # nothing skipped
    assert fake.thread_checks == 5  # the 2 newsletters skip the "already answered?" check
    assert fake.retries == {gmail_client.RETRIES}  # every read request retries on rate limits


def test_fetch_stops_at_the_limit():
    gmail_client._my_address = "me@example.com"
    try:
        emails = gmail_client.list_full(PagedGmail(), query="q", max_results=4)
    finally:
        gmail_client._my_address = None
    assert len(emails) == 4
