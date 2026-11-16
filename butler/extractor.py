"""Extractor: asks the MIT Parley API (see docs/parley.md) to turn emails into to-do proposals.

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

Return ONLY JSON:
{{"items":[{{"action":"new|update","email_id":"...","task_id":null,
"title":"verb-first, ≤ 10 words","due_date":"YYYY-MM-DD or null",
"changes":{{"title":null,"due_date":null}}, "reason":"≤ 15 words why", "confidence":0.0-1.0}}]}}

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
    "required": ["items"],
    "properties": {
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
    return proposals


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
