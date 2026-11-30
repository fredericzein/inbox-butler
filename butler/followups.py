"""Follow-ups (M7): emails I sent that are still waiting for an answer.

How one is found (read-only, nothing is created here):
  1. my Sent folder, 3 to 14 days ago (one Gmail request)
  2. per thread, in code: is the newest message still mine, at least 3 days old, and sent to
     a real person (not only to myself, not to a no-reply address)?
  3. one Parley call: does my last message expect an answer? (prompt C4 in PLAN_V2.md)
     A "no" is remembered by message ID, so the same email is never asked about twice.

Approving one adds a Todoist task "Follow up with <name>" (see bot.approve_followup).
There is no draft and nothing is ever sent: I write the nudge myself in Gmail.

Smoke test (read-only, prints names and one-liners only, remembers nothing):
    uv run python -m butler.followups
"""

import json
import logging
import os
from datetime import datetime, timedelta
from email.utils import getaddresses, parseaddr

from dotenv import load_dotenv

from butler import db, extractor, gmail_client

log = logging.getLogger(__name__)

WAIT_DAYS = 3        # give people this long to answer before suggesting a nudge
LOOKBACK_DAYS = 14   # older than this: probably moved on (and keeps the Gmail search small)
MAX_CHECKS = 15      # Parley calls per session at most; the rest are looked at next time
MIN_CONFIDENCE = 0.6  # below this, a "yes" counts as a "no"
THREAD_MESSAGES = 3  # newest messages Parley sees
TITLE_PREFIX = "Follow up with"

PROMPT = """\
You help {my_name} keep track of emails they sent that never got an answer.
Below is an email thread, oldest first. The LAST message is from {my_name}, sent {days} days
ago, and nobody has answered since.

Decide: does that last message expect an answer or an action from the other person (a
question, a request, a proposal waiting for a yes or no, something they promised to send)?
- NO for: thank-yous, "sounds good", confirmations, FYIs, an answer from {my_name} that closes
  the topic, messages to automated systems, announcements to a group where nobody in
  particular has to answer.
- YES only if {my_name} would reasonably want to nudge them now.

Return ONLY JSON:
{{"needs_followup": true or false,
  "to_name": "first name of the person who should answer (or the organisation's name)",
  "summary": "one line, at most 12 words: what {my_name} is waiting for, e.g. 'their answer on the Friday room booking'",
  "confidence": a number from 0.0 to 1.0}}
If needs_followup is false, to_name and summary are empty strings.

THREAD (oldest first):
{thread_json}
"""

SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["needs_followup", "to_name", "summary", "confidence"],
    "properties": {
        "needs_followup": {"type": "boolean"},
        "to_name": {"type": "string"},
        "summary": {"type": "string"},
        "confidence": {"type": "number"},
    },
}


class FollowupError(Exception):
    """Parley's answer for one thread was unusable."""


# ---------- Step 2: which threads are candidates (code only, no LLM) ----------

def _real(thread):
    """The thread without my unsent drafts."""
    return [m for m in thread if "DRAFT" not in m["labels"]]


def people_to_answer(msg):
    """Addresses in To/Cc that a human could answer from: not me, not no-reply & co."""
    out = []
    for _, address in getaddresses([msg.get("to", ""), msg.get("cc", "")]):
        if address and not extractor.is_from_me(address) and not extractor.AUTOMATED_SENDER.match(address):
            out.append(address)
    return out


def not_a_candidate(thread, now):
    """Why this thread can't get a follow-up, or None if it can (then Parley decides)."""
    messages = _real(thread)
    if not messages:
        return "no messages"
    last = messages[-1]
    if "SENT" not in last["labels"]:
        return "they answered"
    sent_at = datetime.fromtimestamp(last["internal_date"] / 1000)
    if now - sent_at < timedelta(days=WAIT_DAYS):
        return "sent less than 3 days ago"
    if not people_to_answer(last):
        return "no person to answer it"
    return None


def still_waiting(service, thread_id):
    """True if the newest message (drafts aside) in the thread is still mine. Read-only."""
    labels = [l for l in gmail_client.thread_labels(service, thread_id) if "DRAFT" not in l]
    return bool(labels) and "SENT" in labels[-1]


# ---------- Step 3: ask Parley ----------

def ask_parley(thread, days, client=None, model=None):
    """Returns (needs_followup, to_name, summary, confidence). The thread is never logged."""
    load_dotenv()
    client = client or extractor.get_client()
    model = model or os.environ.get("PARLEY_MODEL", extractor.DEFAULT_MODEL)
    context = [{k: m.get(k, "") for k in ("from", "to", "date", "body")} for m in _real(thread)[-THREAD_MESSAGES:]]
    prompt = PROMPT.format(my_name=os.environ["MY_NAME"], days=days,
                           thread_json=json.dumps(context, ensure_ascii=False, indent=1))
    response = client.chat.completions.create(
        model=model,
        messages=[{"role": "user", "content": prompt}],
        response_format={"type": "json_schema",
                         "json_schema": {"name": "followup", "schema": SCHEMA, "strict": True}},
    )
    choice = response.choices[0]
    if choice.finish_reason in ("content_filter", "length"):
        raise FollowupError(f"Parley stopped: {choice.finish_reason}")
    try:
        data = json.loads(choice.message.content)
        confidence = float(data["confidence"])
        return bool(data["needs_followup"]), data["to_name"].strip(), data["summary"].strip(), confidence
    except (TypeError, KeyError, ValueError, json.JSONDecodeError):
        raise FollowupError("not valid JSON")


def make_proposal(thread_id, last, to_name, summary, confidence):
    if not to_name:  # fall back on the first person it went to
        to_name = parseaddr(people_to_answer(last)[0])[1].split("@")[0]
    return {
        "action": "followup",
        "email_id": last["id"],          # MY message that is waiting for an answer
        "thread_id": thread_id,
        "task_id": None,
        "title": f"{TITLE_PREFIX} {to_name}",
        "to_name": to_name,
        "sent_on": datetime.fromtimestamp(last["internal_date"] / 1000).date().isoformat(),
        "due_date": None,
        "changes": {},
        "before": None,
        "reason": summary,
        "confidence": confidence,
        "email_link": f"https://mail.google.com/mail/u/0/#all/{thread_id}",
        "email_from": to_name,
    }


# ---------- All steps ----------

def already_asked(message_ids):
    """Sent messages that already got a follow-up proposal or a remembered "no"."""
    proposed = {p["email_id"] for p in db.recent_proposals(days=LOOKBACK_DAYS + 7)
                if p["section"] == "followup"}
    return db.processed_ids(message_ids) | (proposed & set(message_ids))


def find_followups(service=None, now=None, client=None, remember=True):
    """Follow-up proposals (not saved yet: the bot saves them with the rest of the session).

    remember=False (dry runs): don't store the "no" answers, so nothing is written.
    """
    service = service or gmail_client.get_service()
    now = now or datetime.now()
    refs = gmail_client.sent_messages(service, now - timedelta(days=LOOKBACK_DAYS),
                                      now - timedelta(days=WAIT_DAYS))
    newest_per_thread = {}
    for message_id, thread_id in refs:  # newest first, so the first one per thread wins
        newest_per_thread.setdefault(thread_id, message_id)
    asked = already_asked(list(newest_per_thread.values()))

    proposals, checks = [], 0
    for thread_id, message_id in newest_per_thread.items():
        if message_id in asked:
            continue
        if checks >= MAX_CHECKS:
            log.info("follow-ups: stopped after %d checks, the rest wait for next time", MAX_CHECKS)
            break
        thread = gmail_client.get_thread(service, thread_id)
        why = not_a_candidate(thread, now)
        if why:
            log.info("thread %s: no follow-up (%s)", thread_id, why)
            continue
        last = _real(thread)[-1]
        if last["id"] in asked:
            continue
        checks += 1
        days = (now - datetime.fromtimestamp(last["internal_date"] / 1000)).days
        try:
            needed, to_name, summary, confidence = ask_parley(thread, days, client=client)
        except FollowupError as e:
            log.warning("thread %s: follow-up check failed (%s)", thread_id, e)
            continue  # not remembered: asked again next time
        if needed and summary and confidence >= MIN_CONFIDENCE:
            proposals.append(make_proposal(thread_id, last, to_name, summary, confidence))
        elif remember:
            db.mark_processed([last["id"]])  # remembered "no": never asked again
    return proposals


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    found = find_followups(remember=False)
    print(f"{len(found)} follow-up(s) would be proposed:")
    for p in found:
        print(f"  - {p['title']} (you wrote {p['sent_on']}): {p['reason']}")
