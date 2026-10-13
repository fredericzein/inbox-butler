"""SQLite helpers. Everything lives in one local file: butler.db (git-ignored).

Proposal status flow:  pending → awaiting_date → approved
                        pending / awaiting_date → skipped

Smoke test:  uv run python -m butler.db   (prints proposal counts, processed emails, last run)
"""

import json
import sqlite3
from datetime import datetime, timedelta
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

-- Gmail message IDs we've already sent to the extractor: never processed twice.
CREATE TABLE IF NOT EXISTS processed_emails (
    email_id     TEXT PRIMARY KEY,
    processed_at TEXT NOT NULL
);

-- One row per successful run. started_at is the "since" for the next run's Gmail query.
CREATE TABLE IF NOT EXISTS runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at  TEXT NOT NULL,
    finished_at TEXT NOT NULL,
    n_emails    INTEGER NOT NULL,
    n_proposals INTEGER NOT NULL,
    n_skipped   INTEGER NOT NULL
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


def recent_proposal_titles(days=30):
    """Titles of every proposal (any status) from the last `days` days."""
    since = (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")
    with connect() as conn:
        rows = conn.execute("SELECT payload FROM proposals WHERE created_at >= ?", (since,)).fetchall()
    return [json.loads(r["payload"])["title"] for r in rows]


# ---------- Processed emails and runs ----------

def processed_ids(email_ids):
    """Which of these Gmail IDs were already processed."""
    if not email_ids:
        return set()
    marks = ",".join("?" * len(email_ids))
    with connect() as conn:
        rows = conn.execute(
            f"SELECT email_id FROM processed_emails WHERE email_id IN ({marks})", list(email_ids)
        ).fetchall()
    return {r["email_id"] for r in rows}


def mark_processed(email_ids):
    with connect() as conn:
        conn.executemany(
            "INSERT OR IGNORE INTO processed_emails (email_id, processed_at) VALUES (?, ?)",
            [(i, _now()) for i in email_ids],
        )


def record_run(started_at, n_emails, n_proposals, n_skipped):
    with connect() as conn:
        conn.execute(
            "INSERT INTO runs (started_at, finished_at, n_emails, n_proposals, n_skipped) "
            "VALUES (?, ?, ?, ?, ?)",
            (started_at.isoformat(timespec="seconds"), _now(), n_emails, n_proposals, n_skipped),
        )


def last_successful_run():
    """Start time of the latest successful run as a datetime, or None if there was none."""
    with connect() as conn:
        row = conn.execute("SELECT MAX(started_at) AS t FROM runs").fetchone()
    return datetime.fromisoformat(row["t"]) if row["t"] else None


if __name__ == "__main__":
    with connect() as conn:
        rows = conn.execute("SELECT status, COUNT(*) AS n FROM proposals GROUP BY status").fetchall()
        n_processed = conn.execute("SELECT COUNT(*) FROM processed_emails").fetchone()[0]
    print(f"{DB_FILE.name}:", ", ".join(f"{r['status']}={r['n']}" for r in rows) or "no proposals yet")
    print(f"processed emails: {n_processed}")
    print(f"last successful run: {last_successful_run() or 'never'}")
