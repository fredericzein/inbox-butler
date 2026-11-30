"""The morning session: sections in order, cap of 5, [Next ▶], carry-over, expiry, migration.

Uses a temporary database and a fake Telegram bot: nothing real is touched.
Run:  uv run pytest
"""

import asyncio
import json
import sqlite3
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest

from butler import bot, db


class FakeBot:
    """Records what would be sent to Telegram."""

    def __init__(self):
        self.sent, self.edited, self._next_id = [], [], 100

    async def send_message(self, chat_id, text, **kwargs):
        self._next_id += 1
        self.sent.append(SimpleNamespace(text=text, markup=kwargs.get("reply_markup"), id=self._next_id))
        return SimpleNamespace(message_id=self._next_id)

    async def edit_message_text(self, chat_id=None, message_id=None, text="", **kwargs):
        self.edited.append(SimpleNamespace(id=message_id, text=text, markup=kwargs.get("reply_markup")))

    def texts(self):
        return [m.text for m in self.sent]

    def next_button(self):
        """callback_data of the last [Next ▶] button sent."""
        for m in reversed(self.sent):
            if m.markup and m.markup.inline_keyboard[0][0].callback_data.startswith("next:"):
                return m.markup.inline_keyboard[0][0].callback_data
        return None


class FakeQuery:
    def __init__(self):
        self.edits = []

    async def edit_message_text(self, text, **kwargs):
        self.edits.append(text)


def proposal(n, confidence=0.8):
    return {
        "action": "new", "email_id": f"e{n}", "thread_id": f"t{n}", "task_id": None,
        "title": f"Do thing number {n}", "due_date": None, "changes": {}, "before": None,
        "reason": "because", "confidence": confidence,
        "email_link": f"https://mail.google.com/mail/u/0/#all/t{n}",
        "email_from": f"Person {n} <p{n}@example.com>",
    }


@pytest.fixture(autouse=True)
def temp_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_FILE", tmp_path / "test.db")
    monkeypatch.setattr(bot, "_chat_id", lambda: 1)


def set_created(days_ago):
    """Pretend every open item was created `days_ago` days ago."""
    when = (datetime.now() - timedelta(days=days_ago)).isoformat(timespec="seconds")
    with db.connect() as conn:
        conn.execute("UPDATE proposals SET created_at = ?, updated_at = ?", (when, when))


def run(coro):
    return asyncio.run(coro)


def test_cap_of_five_and_sections_in_order():
    fb = FakeBot()
    run(bot.send_session([proposal(i, confidence=i / 10) for i in range(1, 8)], bot=fb))
    texts = fb.texts()
    assert texts[0].startswith("<b>1/4 📝 To-dos</b> · 5 · 2 more next time")
    items = [t for t in texts if t.startswith("📝")]
    assert len(items) == 5
    assert "Do thing number 7" in items[0]       # most confident first
    assert fb.next_button().startswith("next:")  # waits for me
    assert not any("2/4" in t for t in texts)    # replies not sent yet


def test_privacy_sender_name_only():
    fb = FakeBot()
    run(bot.send_session([proposal(1)], bot=fb))
    item = next(t for t in fb.texts() if t.startswith("📝"))
    assert "Person 1" in item and "p1@example.com" not in item


def test_next_moves_on_once():
    fb = FakeBot()
    run(bot.send_session([proposal(1)], bot=fb))
    _, session_id, key = fb.next_button().split(":")
    q = FakeQuery()
    run(bot.on_next(q, fb, int(session_id), key))
    texts = fb.texts()
    assert any(t.startswith("<b>2/4 ✉️ Replies</b>") for t in texts)
    assert any(t.startswith("<b>3/4 📅 Calendar</b>") for t in texts)
    assert "That's all for today" in texts[-1]
    n = len(texts)
    run(bot.on_next(FakeQuery(), fb, int(session_id), key))  # double tap
    assert len(fb.texts()) == n


def test_empty_session_runs_through_by_itself():
    fb = FakeBot()
    run(bot.send_session([], bot=fb))
    texts = fb.texts()
    assert "nothing new ✅" in texts[0]
    assert "That's all for today" in texts[-1]
    assert fb.next_button() is None


def test_carry_over_comes_first_and_old_message_is_retired():
    fb = FakeBot()
    run(bot.send_session([proposal(1, confidence=0.1)], bot=fb))
    old_id = next(m.id for m in fb.sent if m.text.startswith("📝"))
    set_created(days_ago=1)

    fb2 = FakeBot()
    run(bot.send_session([proposal(2, confidence=0.9)], bot=fb2))
    items = [t for t in fb2.texts() if "📝" in t and not t.startswith("<b>")]
    assert items[0].startswith("↩︎ <i>from ")      # yesterday's item first, despite low confidence
    assert "Do thing number 1" in items[0]
    assert [e.id for e in fb2.edited] == [old_id]  # its old message lost its buttons
    assert fb2.edited[0].markup is None


def test_items_expire_after_three_days():
    run(bot.send_session([proposal(1)], bot=FakeBot()))
    set_created(days_ago=4)
    fb = FakeBot()
    run(bot.send_session([], bot=fb))
    assert "nothing new ✅" in fb.texts()[0]
    assert db.get_proposal(1)["status"] == "expired"


def test_awaiting_date_from_yesterday_goes_back_to_pending():
    run(bot.send_session([proposal(1)], bot=FakeBot()))
    assert db.move_status(1, ["pending"], "awaiting_date")
    set_created(days_ago=1)
    db.tidy_open_items(date.today())
    assert db.get_proposal(1)["status"] == "pending"
    assert db.latest_awaiting_date() is None  # a typed date can't land on yesterday's item


def test_migration_keeps_v1_rows_and_drops_subjects(tmp_path):
    # A database as v1 left it: no section/shown_on columns, subjects in the payload.
    conn = sqlite3.connect(db.DB_FILE)
    conn.execute("""CREATE TABLE proposals (id INTEGER PRIMARY KEY AUTOINCREMENT, action TEXT NOT NULL,
        email_id TEXT NOT NULL, payload TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
        message_id INTEGER, todoist_task_id TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)""")
    payload = dict(proposal(1), email_subject="Secret subject")
    conn.execute("INSERT INTO proposals (action, email_id, payload, status, created_at, updated_at) "
                 "VALUES ('new', 'e1', ?, 'approved', '2026-10-14T11:00:00', '2026-10-14T11:00:00')",
                 (json.dumps(payload),))
    conn.commit()
    conn.close()

    p = db.get_proposal(1)
    assert p["status"] == "approved" and p["section"] == "todo"
    assert "email_subject" not in p
    with db.connect() as conn:
        assert "Secret subject" not in conn.execute("SELECT payload FROM proposals").fetchone()[0]
