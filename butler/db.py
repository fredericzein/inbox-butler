"""SQLite helpers. Everything lives in one local file: butler.db (git-ignored).

Proposal status flow:  pending → awaiting_date → approved
                        pending / awaiting_date → skipped
                        pending / awaiting_date → expired   (not answered within 3 days,
                                                             or a newer email replaced a reply)

Each proposal belongs to a section: todo (v1), reply (M3), event (M4) or followup (M7).
Privacy: we store IDs, the proposal (title, one-line reason, sender name, dates) and my
decisions. Never email subjects, bodies or draft text.

Smoke test:  uv run python -m butler.db   (prints proposal counts, processed emails, last run)
"""

import json
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

DB_FILE = Path(__file__).resolve().parent.parent / "butler.db"

# Which section each kind of proposal belongs to.
SECTION_OF_ACTION = {"new": "todo", "update": "todo", "reply": "reply", "event": "event",
                     "followup": "followup"}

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
    -- section and shown_on are added by _migrate() below, so old databases get them too
);

-- One row per morning session (/morning or /checknew). `section` is where it stands now:
-- todo → reply → event → followup → done. [Next ▶] moves it on with one conditional UPDATE.
CREATE TABLE IF NOT EXISTS sessions (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    day        TEXT NOT NULL,
    section    TEXT NOT NULL,
    created_at TEXT NOT NULL
);

-- Gmail message IDs we've already sent to the extractor: never processed twice.
-- Also my SENT messages that Parley said need no follow-up (M7), so they're never asked again.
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
    _migrate(conn)
    return conn


def _migrate(conn):
    """Bring a v1 database up to v2. Safe to run every time: it only does what's missing.

    - adds proposals.section (old rows are all to-dos), proposals.shown_on, proposals.session_id
    - adds sessions.kind, started_at, finished_at (for the trial report, M6)
    - removes email subjects that v1 stored in payloads (v2 privacy rule)
    """
    columns = {r["name"] for r in conn.execute("PRAGMA table_info(proposals)")}
    if "section" not in columns:
        conn.execute("ALTER TABLE proposals ADD COLUMN section TEXT NOT NULL DEFAULT 'todo'")
    if "shown_on" not in columns:
        conn.execute("ALTER TABLE proposals ADD COLUMN shown_on TEXT")  # day last shown in Telegram
    if "session_id" not in columns:
        conn.execute("ALTER TABLE proposals ADD COLUMN session_id INTEGER")  # session that last showed it
    session_columns = {r["name"] for r in conn.execute("PRAGMA table_info(sessions)")}
    for name in ("kind", "started_at", "finished_at"):  # kind: morning / checknew / script
        if name not in session_columns:
            conn.execute(f"ALTER TABLE sessions ADD COLUMN {name} TEXT")
    for row in conn.execute("SELECT id, payload FROM proposals WHERE payload LIKE '%\"email_subject\"%'").fetchall():
        p = json.loads(row["payload"])
        p.pop("email_subject", None)
        conn.execute("UPDATE proposals SET payload = ? WHERE id = ?", (json.dumps(p), row["id"]))
    conn.commit()


def _to_dict(row):
    if row is None:
        return None
    p = json.loads(row["payload"])
    p.update({k: row[k] for k in ("id", "status", "message_id", "todoist_task_id", "session_id",
                                  "section", "shown_on", "created_at", "updated_at")})
    return p


def add_proposal(proposal, section="todo"):
    """Store a proposal as pending (not shown yet) and return its short id."""
    with connect() as conn:
        cur = conn.execute(
            "INSERT INTO proposals (action, email_id, payload, section, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (proposal["action"], proposal["email_id"], json.dumps(proposal), section, _now(), _now()),
        )
        return cur.lastrowid


def mark_shown(proposal_id, message_id, day, session_id=None):
    """Remember which Telegram message shows this proposal now, on which day, in which session."""
    with connect() as conn:
        conn.execute("UPDATE proposals SET message_id = ?, shown_on = ?, session_id = ? WHERE id = ?",
                     (message_id, day.isoformat(), session_id, proposal_id))


def set_result_id(proposal_id, key, value):
    """Remember what an approval created (e.g. draft_id, calendar_event_id): an ID, never content.
    The trial report uses it to check the draft/event really exists."""
    with connect() as conn:
        row = conn.execute("SELECT payload FROM proposals WHERE id = ?", (proposal_id,)).fetchone()
        p = json.loads(row["payload"])
        p[key] = value
        conn.execute("UPDATE proposals SET payload = ? WHERE id = ?", (json.dumps(p), proposal_id))


# ---------- Morning sessions: carry-over, expiry, the cap of 5 ----------

def tidy_open_items(today, keep_days=3):
    """Run at the start of each session. Returns (n_expired, n_reset).

    - pending / awaiting_date items created more than `keep_days` days ago → expired
    - awaiting_date items from earlier days → back to pending (their date picker is gone,
      and a typed date must only ever go to something I tapped Add on today)
    """
    cutoff = (today - timedelta(days=keep_days)).isoformat()
    with connect() as conn:
        expired = conn.execute(
            "UPDATE proposals SET status = 'expired', updated_at = ? "
            "WHERE status IN ('pending', 'awaiting_date') AND substr(created_at, 1, 10) < ?",
            (_now(), cutoff),
        ).rowcount
        reset = conn.execute(
            "UPDATE proposals SET status = 'pending', updated_at = ? "
            "WHERE status = 'awaiting_date' AND substr(updated_at, 1, 10) < ?",
            (_now(), today.isoformat()),
        ).rowcount
    return expired, reset


def open_items(section, today):
    """All pending items of a section in the order they should be shown:
    carry-overs from earlier days first, then the most confident, then oldest first."""
    with connect() as conn:
        rows = conn.execute("SELECT * FROM proposals WHERE section = ? AND status = 'pending'",
                            (section,)).fetchall()
    items = [_to_dict(r) for r in rows]
    items.sort(key=lambda p: (not is_carry_over(p, today), -p.get("confidence", 0), p["id"]))
    return items


def is_carry_over(p, today):
    """True if this item was created before today (so it's coming back from an earlier day)."""
    return p["created_at"][:10] < today.isoformat()


def supersede_replies(thread_id):
    """A newer email arrived in this thread: older open reply cards for it expire.
    Returns those proposals (so the bot can take the buttons off their messages)."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM proposals WHERE section = 'reply' AND status = 'pending' "
            "AND json_extract(payload, '$.thread_id') = ?", (thread_id,)).fetchall()
        conn.execute(
            "UPDATE proposals SET status = 'expired', updated_at = ? WHERE section = 'reply' "
            "AND status = 'pending' AND json_extract(payload, '$.thread_id') = ?", (_now(), thread_id))
    return [_to_dict(r) for r in rows]


def create_session(day, first_section, kind="script", started_at=None):
    """`started_at`: when I asked for it (/morning), which is before the email was read."""
    started = (started_at or datetime.now()).isoformat(timespec="seconds")
    with connect() as conn:
        return conn.execute(
            "INSERT INTO sessions (day, section, created_at, kind, started_at) VALUES (?, ?, ?, ?, ?)",
            (day.isoformat(), first_section, _now(), kind, started)).lastrowid


def get_session(session_id):
    with connect() as conn:
        row = conn.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
    return dict(row) if row else None


def sessions_on(day):
    with connect() as conn:
        rows = conn.execute("SELECT * FROM sessions WHERE day = ? ORDER BY id", (day.isoformat(),)).fetchall()
    return [dict(r) for r in rows]


def session_items(session_id):
    """Every proposal last shown in this session."""
    with connect() as conn:
        rows = conn.execute("SELECT * FROM proposals WHERE session_id = ? ORDER BY id", (session_id,)).fetchall()
    return [_to_dict(r) for r in rows]


def move_session(session_id, from_section, to_section):
    """Move a session to the next section, only if it's still at `from_section`.
    Same idea as move_status: a double tap on [Next ▶] only works once."""
    with connect() as conn:
        cur = conn.execute("UPDATE sessions SET section = ? WHERE id = ? AND section = ?",
                           (to_section, session_id, from_section))
        if cur.rowcount == 1 and to_section == "done":
            conn.execute("UPDATE sessions SET finished_at = ? WHERE id = ?", (_now(), session_id))
        return cur.rowcount == 1


def get_proposal(proposal_id):
    with connect() as conn:
        row = conn.execute("SELECT * FROM proposals WHERE id = ?", (proposal_id,)).fetchone()
    return _to_dict(row)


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


def recent_proposals(days=30):
    """Every proposal (any status) from the last `days` days, as dicts."""
    since = (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")
    with connect() as conn:
        rows = conn.execute("SELECT * FROM proposals WHERE created_at >= ?", (since,)).fetchall()
    return [_to_dict(r) for r in rows]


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
