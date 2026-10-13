"""SQLite helpers. Everything lives in one local file: butler.db (git-ignored).

Proposal status flow:  pending → awaiting_date → approved
                        pending / awaiting_date → skipped

Smoke test:  uv run python -m butler.db   (prints proposal counts per status)
"""

import json
import sqlite3
from datetime import datetime
from pathlib import Path

DB_FILE = Path(__file__).resolve().parent.parent / "butler.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS proposals (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,  -- short id used on Telegram buttons
    action          TEXT NOT NULL,                      -- new / update
    email_id        TEXT NOT NULL,
    payload         TEXT NOT NULL,                      -- the full proposal as JSON (no email body)
    status          TEXT NOT NULL DEFAULT 'pending',
    message_id      INTEGER,                            -- Telegram message showing this proposal
    todoist_task_id TEXT,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);
"""


def _now():
    return datetime.now().isoformat(timespec="seconds")


def connect():
    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row  # rows behave like dicts: row["title"]
    conn.executescript(SCHEMA)
    return conn


def _to_dict(row):
    if row is None:
        return None
    p = json.loads(row["payload"])
    p.update({k: row[k] for k in ("id", "status", "message_id", "todoist_task_id")})
    return p


def add_proposal(proposal):
    """Store a proposal as pending and return its short id."""
    with connect() as conn:
        cur = conn.execute(
            "INSERT INTO proposals (action, email_id, payload, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (proposal["action"], proposal["email_id"], json.dumps(proposal), _now(), _now()),
        )
        return cur.lastrowid


def get_proposal(proposal_id):
    with connect() as conn:
        row = conn.execute("SELECT * FROM proposals WHERE id = ?", (proposal_id,)).fetchone()
    return _to_dict(row)


def set_message_id(proposal_id, message_id):
    with connect() as conn:
        conn.execute("UPDATE proposals SET message_id = ? WHERE id = ?", (message_id, proposal_id))


def set_todoist_task_id(proposal_id, task_id):
    with connect() as conn:
        conn.execute("UPDATE proposals SET todoist_task_id = ? WHERE id = ?", (task_id, proposal_id))


def move_status(proposal_id, from_statuses, to_status):
    """Change status only if it is currently one of `from_statuses`. Returns True if it changed.

    This is a single SQL statement, so if a button is tapped twice only the first tap "wins"
    and the second one sees False. That's what stops duplicate Todoist tasks.
    """
    marks = ",".join("?" * len(from_statuses))
    with connect() as conn:
        cur = conn.execute(
            f"UPDATE proposals SET status = ?, updated_at = ? WHERE id = ? AND status IN ({marks})",
            (to_status, _now(), proposal_id, *from_statuses),
        )
        return cur.rowcount == 1


def latest_awaiting_date():
    """The proposal you most recently tapped Add on that still needs a deadline (or None)."""
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM proposals WHERE status = 'awaiting_date' "
            "ORDER BY updated_at DESC, id DESC LIMIT 1"
        ).fetchone()
    return _to_dict(row)


if __name__ == "__main__":
    with connect() as conn:
        rows = conn.execute("SELECT status, COUNT(*) AS n FROM proposals GROUP BY status").fetchall()
    print(f"{DB_FILE.name}:", ", ".join(f"{r['status']}={r['n']}" for r in rows) or "no proposals yet")
