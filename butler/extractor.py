"""Extractor: asks the MIT Parley API (see docs/parley.md) to turn emails into proposals:
to-dos (new/update, v1), replies (M3) and calendar events (M4). One call per email returns all three.

Smoke test:  uv run python -m butler.extractor   (ping only, uses the free Llama model)
Real test:   uv run python scripts/run_once.py --dry-run --fixtures
"""

import json
import logging
import os
import re
from datetime import date
from email.utils import parseaddr

from dotenv import load_dotenv
from openai import OpenAI

log = logging.getLogger(__name__)

PARLEY_BASE_URL = "https://parley.api.mit.edu/v1"
# Model is a setting, not a secret: override with PARLEY_MODEL in .env.
DEFAULT_MODEL = "openai/gpt-5.6-terra"

# The extraction prompt from PLAN.md section C. Keep the two in sync when you tweak it.
PROMPT_TEMPLATE = """\
You are an assistant that finds action items for {my_name} ({my_email}) in their email.

An action item is something {my_name} personally needs to do: reply with information, submit,
sign, pay, register, prepare, attend-and-prepare, or follow up. NOT action items: newsletters,
receipts, notifications, FYIs, marketing, things others will do, events with no prep needed,
security/login alerts and sign-in codes (unless they ask for a specific action). Bills with an
amount due ARE action items ("Pay ...").

Today is {today} ({weekday}). Convert relative dates ("by Friday") to YYYY-MM-DD.

Here are {my_name}'s current open Todoist tasks:
{open_tasks_json}

For each email below, decide:
- "new": an action item not covered by any open task
- "update": an email that changes an existing task (deadline, details). Include task_id,
  set "title" to the task's current content, and in "changes" fill only the fields that
  change (leave the others null).
- or nothing.
Never propose something already covered by an open task without changes.
Choose "update" only when you are confident the email is about that exact task. If unsure,
propose "new" and mention the possible matching task in the reason.

Also decide whether the email needs a written REPLY from {my_name} personally. Yes for a direct
question, a request for information or a decision, or a scheduling question addressed to
{my_name}. No for newsletters, notifications, receipts, mass emails, FYIs, emails where {my_name}
is only CC'd and nobody asks them anything (see "addressed_to_me"), formal invitations to an event
with a fixed date that only ask for an RSVP (those go under "events" as "rsvp"), or anything fully
covered by an action item above (e.g. "fill in the form"). A personal question such as "are you
in?" or "can you join us?" IS a reply. If the only thing {my_name} needs to do is answer the email itself, put it under
"replies" and NOT under "items". At most one reply per email. "to_name" is the sender's first name. "summary" says what
{my_name}'s reply would say, ≤ 15 words, e.g. "Confirm Thursday 3pm works and ask which room".

Also find dates {my_name} would want on their CALENDAR:
- "event": a meeting, talk, class change or social event {my_name} is invited to or takes part
  in, with a date (and a time if given),
- "rsvp": an invitation that asks {my_name} to respond; "date" is the event's date, "rsvp_by"
  the response deadline if given,
- "deadline": an important date with NO action of its own (e.g. "last day to drop a class").
  Anything {my_name} must DO goes in "items" instead, not here.
Only dates that are already fixed: if the date or time is still being decided (e.g. someone asks
which slot works), that is a REPLY, not an event. Skip promotional events, webinars from mailing
lists, events {my_name} is clearly not invited to, and dates in the past. Choosing events never
changes the decision about replies above: an email can have both. "title" ≤ 8 words. "start_time"/"end_time" are HH:MM (24h) or null;
a null start_time means all-day. "summary" ≤ 15 words.

Return ONLY JSON ("items", "replies" and "events" may be empty lists):
{{"items":[{{"action":"new|update","email_id":"...","task_id":null,
"title":"verb-first, ≤ 10 words","due_date":"YYYY-MM-DD or null",
"changes":{{"title":null,"due_date":null}}, "reason":"≤ 15 words why", "confidence":0.0-1.0}}],
"replies":[{{"email_id":"...","to_name":"...","summary":"...","confidence":0.0-1.0}}],
"events":[{{"kind":"event|rsvp|deadline","title":"...","date":"YYYY-MM-DD","start_time":null,
"end_time":null,"location":null,"rsvp_by":null,"summary":"...","confidence":0.0-1.0}}]}}

EMAILS:
{emails_json}
"""

# JSON schema sent to Parley so OpenAI/Gemini models are forced to return this exact shape.
# Strict mode needs every field listed in "required" and no free-form objects, so "changes"
# has fixed fields (null = unchanged) instead of being an open {}.
_NULLABLE_STRING = {"type": ["string", "null"]}
RESPONSE_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["items", "replies", "events"],
    "properties": {
        "events": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["kind", "title", "date", "start_time", "end_time", "location",
                             "rsvp_by", "summary", "confidence"],
                "properties": {
                    "kind": {"type": "string", "enum": ["event", "rsvp", "deadline"]},
                    "title": {"type": "string"},
                    "date": {"type": "string"},
                    "start_time": _NULLABLE_STRING,
                    "end_time": _NULLABLE_STRING,
                    "location": _NULLABLE_STRING,
                    "rsvp_by": _NULLABLE_STRING,
                    "summary": {"type": "string"},
                    "confidence": {"type": "number"},
                },
            },
        },
        "replies": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["email_id", "to_name", "summary", "confidence"],
                "properties": {
                    "email_id": {"type": "string"},
                    "to_name": {"type": "string"},
                    "summary": {"type": "string"},
                    "confidence": {"type": "number"},
                },
            },
        },
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["action", "email_id", "task_id", "title", "due_date",
                             "changes", "reason", "confidence"],
                "properties": {
                    "action": {"type": "string", "enum": ["new", "update"]},
                    "email_id": {"type": "string"},
                    "task_id": _NULLABLE_STRING,
                    "title": {"type": "string"},
                    "due_date": _NULLABLE_STRING,
                    "changes": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["title", "due_date"],
                        "properties": {"title": _NULLABLE_STRING, "due_date": _NULLABLE_STRING},
                    },
                    "reason": {"type": "string"},
                    "confidence": {"type": "number"},
                },
            },
        }
    },
}

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# Emails from these senders never become proposals, so we don't even send them to Parley.
# Todoist's own reminder/digest emails describe tasks that already live (or lived) in Todoist.
IGNORED_SENDER_DOMAINS = ("todoist.com",)


def sender_name(from_header):
    """'Ana Pérez <ana@x.org>' -> 'Ana Pérez'; a bare 'ana@x.org' stays as it is."""
    name, address = parseaddr(from_header)
    return name.strip('" ') or address or from_header


class ExtractionError(Exception):
    """Parley's reply for one email was unusable (bad JSON, blocked, cut off...)."""


def get_client():
    load_dotenv()
    # Parley is OpenAI-compatible, so we use the official openai package pointed at Parley.
    return OpenAI(base_url=PARLEY_BASE_URL, api_key=os.environ["PARLEY_API_KEY"])


def ping(model=None):
    """Send a tiny prompt and return the model's reply text."""
    model = model or os.environ.get("PARLEY_MODEL", DEFAULT_MODEL)
    response = get_client().chat.completions.create(
        model=model,
        messages=[{"role": "user", "content": "Say hi to Inbox Butler in one short sentence."}],
        max_tokens=50,
    )
    choice = response.choices[0]
    if choice.finish_reason == "content_filter":
        return f"(blocked by content filter: {choice.message.refusal})"
    return choice.message.content


def build_prompt(email, open_tasks, today=None):
    """Fill in the section C prompt for a single email."""
    load_dotenv()
    today = today or date.today()
    # Send only what the model needs: smaller prompt, and no Todoist internals.
    tasks = [
        {"id": t["id"], "content": t["content"], "due": (t.get("due") or {}).get("date")}
        for t in open_tasks
    ]
    email_for_llm = {k: email.get(k, "") for k in ("id", "thread_id", "from", "subject", "date", "body")}
    email_for_llm["addressed_to_me"] = email.get("addressed", "unknown")  # "to", "cc" or "other"
    return PROMPT_TEMPLATE.format(
        my_name=os.environ["MY_NAME"],
        my_email=os.environ["MY_EMAIL"],
        today=today.isoformat(),
        weekday=today.strftime("%A"),
        open_tasks_json=json.dumps(tasks, ensure_ascii=False),
        emails_json=json.dumps([email_for_llm], ensure_ascii=False, indent=1),
    )


def validate(raw_text, email, tasks_by_id):
    """Parse and check the model's reply. Returns a list of clean proposal dicts.

    We check even though json_schema should guarantee the shape: docs/parley.md says
    some models only do best-effort JSON, and the schema can't check dates or task IDs.
    """
    try:
        data = json.loads(raw_text)
    except (TypeError, json.JSONDecodeError) as e:
        raise ExtractionError(f"not valid JSON ({e})")
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        raise ExtractionError('missing "items" list')

    proposals = []
    for item in data["items"]:
        if not isinstance(item, dict):
            raise ExtractionError("item is not an object")
        action = item.get("action")
        if action not in ("new", "update"):
            raise ExtractionError(f"bad action {action!r}")
        title = (item.get("title") or "").strip()
        if not title:
            raise ExtractionError("empty title")
        due = item.get("due_date")
        if due is not None and not DATE_RE.match(str(due)):
            raise ExtractionError(f"bad due_date {due!r}")
        try:
            confidence = float(item.get("confidence"))
        except (TypeError, ValueError):
            raise ExtractionError("confidence is not a number")
        if not 0.0 <= confidence <= 1.0:
            raise ExtractionError(f"confidence {confidence} out of range")
        task_id = item.get("task_id")
        if action == "update" and task_id not in tasks_by_id:
            raise ExtractionError(f"update points to unknown task_id {task_id!r}")
        changes = item.get("changes") or {}
        if changes.get("due_date") and not DATE_RE.match(str(changes["due_date"])):
            raise ExtractionError(f"bad changes.due_date {changes['due_date']!r}")
        changes = {k: v for k, v in changes.items() if v is not None}

        before = None
        if action == "update":
            # Remember the task as it is now, so the digest can show before → after,
            # and drop "changes" that are already true (e.g. same due date).
            task = tasks_by_id[task_id]
            before = {"title": task["content"], "due_date": ((task.get("due") or {}).get("date") or "")[:10] or None}
            changes = {k: v for k, v in changes.items() if v != before[k]}
            if not changes:
                log.info("email %s: update for task %s changes nothing, dropped", email["id"], task_id)
                continue

        proposals.append({
            "action": action,
            # Trust our own IDs, not the model's copy of them.
            "email_id": email["id"],
            "thread_id": email["thread_id"],
            "task_id": task_id if action == "update" else None,
            "title": title,
            "due_date": due,
            "changes": changes,
            "before": before,  # the task's current title/due (updates only)
            "reason": (item.get("reason") or "").strip(),
            "confidence": confidence,
            "email_link": f"https://mail.google.com/mail/u/0/#all/{email['thread_id']}",
            # Sender's NAME only (no address, no subject): that's all Telegram may show.
            "email_from": sender_name(email.get("from", "")),
        })
    proposals.extend(_validate_replies(data, email))
    proposals.extend(_validate_events(data, email))
    return proposals


TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
MAX_EVENTS_PER_EMAIL = 3


def _minutes(hhmm):
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def _validate_events(data, email, today=None):
    """Clean calendar proposals from the model's "events" list.

    Fixed in code rather than trusted: past dates are dropped, deadlines are all-day,
    a missing or impossible end time becomes start + 1 hour (capped at 23:59).
    """
    today = today or date.today()
    events = data.get("events")
    if not isinstance(events, list):
        raise ExtractionError('missing "events" list')
    out = []
    for item in events[:MAX_EVENTS_PER_EMAIL]:
        if not isinstance(item, dict):
            raise ExtractionError("event is not an object")
        kind = item.get("kind")
        if kind not in ("event", "rsvp", "deadline"):
            raise ExtractionError(f"bad event kind {kind!r}")
        title = (item.get("title") or "").strip()
        if not title:
            raise ExtractionError("empty event title")
        day = str(item.get("date") or "")
        if not DATE_RE.match(day):
            raise ExtractionError(f"bad event date {day!r}")
        if day < today.isoformat():
            log.info("email %s: event in the past dropped", email["id"])
            continue
        start, end = item.get("start_time"), item.get("end_time")
        if kind == "deadline" or not (start and TIME_RE.match(str(start))):
            start = end = None  # all-day
        elif not (end and TIME_RE.match(str(end))) or _minutes(end) <= _minutes(start):
            m = min(_minutes(start) + 60, 23 * 60 + 59)
            end = f"{m // 60:02d}:{m % 60:02d}"
        rsvp_by = item.get("rsvp_by")
        if rsvp_by is not None and not DATE_RE.match(str(rsvp_by)):
            raise ExtractionError(f"bad rsvp_by {rsvp_by!r}")
        try:
            confidence = float(item.get("confidence"))
        except (TypeError, ValueError):
            raise ExtractionError("event confidence is not a number")
        if not 0.0 <= confidence <= 1.0:
            raise ExtractionError(f"event confidence {confidence} out of range")
        out.append({
            "action": "event",
            "kind": kind,
            "email_id": email["id"],          # our own IDs, not the model's copy
            "thread_id": email["thread_id"],
            "task_id": None,
            "title": title,
            "date": day,
            "start_time": start,
            "end_time": end,
            "location": (item.get("location") or "").strip() or None,
            "rsvp_by": rsvp_by if kind == "rsvp" else None,
            "conflicts": [],                  # filled in by pipeline.check_calendar
            "due_date": None,
            "changes": {},
            "before": None,
            "reason": (item.get("summary") or "").strip(),
            "confidence": confidence,
            "email_link": f"https://mail.google.com/mail/u/0/#all/{email['thread_id']}",
            "email_from": sender_name(email.get("from", "")),
        })
    return out


# Senders that are machines, not people: nobody reads a reply to these.
AUTOMATED_SENDER = re.compile(
    r"^(no-?reply|do-?not-?reply|notifications?|notify|alerts?|mailer-daemon|newsletters?|news|"
    r"updates?|info|support|billing|account|marketing|hello|team)([+.\-_][^@]*)?@", re.I)


def is_from_me(from_header):
    """True if I sent this myself: my Gmail address, or my own name from another account
    (e.g. my MIT address). Replying to myself makes no sense."""
    load_dotenv()
    name, address = parseaddr(from_header)
    my_email, my_name = os.environ.get("MY_EMAIL", "").lower(), os.environ.get("MY_NAME", "").lower()
    return bool(address and address.lower() == my_email) or bool(name and name.strip('" ').lower() == my_name)


def reply_block_reason(email):
    """Why this email can never get a reply proposal (checked in code), or None if it can."""
    address = parseaddr(email.get("from", ""))[1]
    if is_from_me(email.get("from", "")):
        return "sent by me"
    if email.get("list_unsubscribe"):
        return "mailing list"
    if AUTOMATED_SENDER.match(address):
        return "automated sender"
    if email.get("answered"):
        return "already answered"
    return None


def _validate_replies(data, email):
    """Clean reply proposals from the model's "replies" list (at most one per email)."""
    replies = data.get("replies")
    if not isinstance(replies, list):
        raise ExtractionError('missing "replies" list')
    if not replies:
        return []
    blocked = reply_block_reason(email)
    if blocked:
        log.info("email %s: reply dropped (%s)", email["id"], blocked)
        return []
    item = replies[0]
    if not isinstance(item, dict):
        raise ExtractionError("reply is not an object")
    summary = (item.get("summary") or "").strip()
    if not summary:
        raise ExtractionError("empty reply summary")
    try:
        confidence = float(item.get("confidence"))
    except (TypeError, ValueError):
        raise ExtractionError("reply confidence is not a number")
    if not 0.0 <= confidence <= 1.0:
        raise ExtractionError(f"reply confidence {confidence} out of range")
    name = sender_name(email.get("from", ""))
    to_name = (item.get("to_name") or "").strip() or name.split()[0]
    return [{
        "action": "reply",
        "email_id": email["id"],          # our own IDs, not the model's copy
        "thread_id": email["thread_id"],
        "task_id": None,
        "title": f"Reply to {to_name}",
        "to_name": to_name,
        "due_date": None,
        "changes": {},
        "before": None,
        "reason": summary,                # the one-line summary of the proposed reply
        "confidence": confidence,
        "email_link": f"https://mail.google.com/mail/u/0/#all/{email['thread_id']}",
        "email_from": name,
    }]


def _ask_parley(client, model, prompt):
    """One Parley call. Returns the raw reply text or raises ExtractionError."""
    response = client.chat.completions.create(
        model=model,
        messages=[{"role": "user", "content": prompt}],
        response_format={
            "type": "json_schema",
            "json_schema": {"name": "proposals", "schema": RESPONSE_SCHEMA, "strict": True},
        },
    )
    choice = response.choices[0]
    if choice.finish_reason == "content_filter":
        raise ExtractionError("blocked by content filter")
    if choice.finish_reason == "length":
        raise ExtractionError("reply was cut off (length)")
    return choice.message.content


def extract_one(email, open_tasks, client=None, model=None):
    """Proposals for one email. Retries once on a bad reply, then raises ExtractionError."""
    client = client or get_client()
    model = model or os.environ.get("PARLEY_MODEL", DEFAULT_MODEL)
    prompt = build_prompt(email, open_tasks)
    tasks_by_id = {t["id"]: t for t in open_tasks}

    for attempt in (1, 2):
        try:
            return validate(_ask_parley(client, model, prompt), email, tasks_by_id)
        except ExtractionError as e:
            # Log the email ID and the reason only, never the body or the model's reply.
            log.warning("email %s: attempt %d failed: %s", email["id"], attempt, e)
            if attempt == 2:
                raise


def is_ignored_sender(email):
    """True if the email comes from a domain in IGNORED_SENDER_DOMAINS (or a subdomain)."""
    match = re.search(r"@([\w.-]+)", email.get("from", ""))
    domain = match.group(1).lower() if match else ""
    return any(domain == d or domain.endswith("." + d) for d in IGNORED_SENDER_DOMAINS)


def extract(emails, open_tasks):
    """Turn emails into proposals. Returns (proposals, skipped_email_ids).

    One Parley call per email, so one bad reply only costs us that email.
    """
    client = get_client()
    proposals, skipped = [], []
    for email in emails:
        if is_ignored_sender(email):
            log.info("email %s: ignored sender, not sent to Parley", email["id"])
            continue
        try:
            proposals.extend(extract_one(email, open_tasks, client=client))
        except ExtractionError:
            log.error("email %s: skipped after 2 failed attempts", email["id"])
            skipped.append(email["id"])
    return proposals, skipped


if __name__ == "__main__":
    load_dotenv()
    # The free Llama model is enough for a hello-world and costs no credits.
    print("Parley says:", ping(model="llama-4-maverick-17b"))
