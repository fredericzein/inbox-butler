"""Reply drafts (M3): turn an approved reply proposal into a Gmail DRAFT in the right thread.

Only called after I tap Approve. Steps:
  1. re-read the thread from Gmail (nothing about the email is stored in our database)
  2. ask Parley for the reply text (prompt C3 in PLAN_V2.md)
  3. build the reply: To, "Re:" subject, In-Reply-To and References, so Gmail files it in
     the same conversation
  4. save it as a draft with the thread's ID

The draft text is never logged, stored or shown in Telegram. I edit and send it in Gmail myself.
This module never sends anything (tests/test_no_send.py checks that).

Smoke test (read-only, builds the reply headers for a real thread, prints headers only):
    uv run python -m butler.replies <thread_id>
"""

import base64
import json
import logging
import os
import re
import sys
from email.message import EmailMessage

from dotenv import load_dotenv

from butler import extractor, gmail_client

log = logging.getLogger(__name__)

THREAD_MESSAGES = 3  # how many of the newest messages Parley sees as context

DRAFT_PROMPT = """\
Write a short reply email from {my_name} to {to_name}. It should do this: {summary}.
Use the thread below for context. Match the tone of the thread (formal if they are formal).
Keep it under 120 words. No subject line. Don't invent facts or use placeholders like [date]:
if something is missing, write around it so {my_name} can add it when editing.
Sign off with "{my_first_name}".
Return ONLY JSON: {{"body": "..."}}

THREAD (oldest first):
{thread_json}
"""

DRAFT_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["body"],
    "properties": {"body": {"type": "string"}},
}


class AlreadyAnswered(Exception):
    """The newest message in the thread is mine: no draft needed."""


class DraftError(Exception):
    """Parley's draft was unusable (blocked, cut off, empty)."""


def message_to_answer(thread):
    """The newest message in the thread that someone else sent (not mine, not a draft)."""
    if "SENT" in thread[-1]["labels"]:
        raise AlreadyAnswered()
    for msg in reversed(thread):
        if "SENT" not in msg["labels"] and "DRAFT" not in msg["labels"]:
            return msg
    raise AlreadyAnswered()


def reply_subject(subject):
    """'Lunch?' -> 'Re: Lunch?'; 'RE: Lunch?' stays as it is (no 'Re: Re:')."""
    subject = subject or ""
    return subject if re.match(r"^\s*re\s*:", subject, re.I) else f"Re: {subject}".strip()


def build_reply(original, body):
    """The reply as an email message, with the headers that keep it in the same thread.

    In-Reply-To = the Message-ID we answer. References = its References + its Message-ID.
    No From header: Gmail fills in my address when I send the draft.
    """
    reply = EmailMessage()
    reply["To"] = original["reply_to"] or original["from"]
    reply["Subject"] = reply_subject(original["subject"])
    if original["message_id"]:
        reply["In-Reply-To"] = original["message_id"]
        reply["References"] = " ".join(x for x in (original["references"], original["message_id"]) if x)
    reply.set_content(body)
    return reply


def encode(message):
    """Gmail wants the whole email base64url-encoded."""
    return base64.urlsafe_b64encode(message.as_bytes()).decode()


def write_body(thread, proposal, client=None, model=None):
    """Ask Parley for the reply text. Returns the text (never logged)."""
    load_dotenv()
    client = client or extractor.get_client()
    model = model or os.environ.get("PARLEY_MODEL", extractor.DEFAULT_MODEL)
    my_name = os.environ["MY_NAME"]
    context = [{k: m[k] for k in ("from", "date", "body")} for m in thread[-THREAD_MESSAGES:]]
    prompt = DRAFT_PROMPT.format(
        my_name=my_name, my_first_name=my_name.split()[0], to_name=proposal["to_name"],
        summary=proposal["reason"], thread_json=json.dumps(context, ensure_ascii=False, indent=1),
    )
    response = client.chat.completions.create(
        model=model,
        messages=[{"role": "user", "content": prompt}],
        response_format={"type": "json_schema",
                         "json_schema": {"name": "draft", "schema": DRAFT_SCHEMA, "strict": True}},
    )
    choice = response.choices[0]
    if choice.finish_reason in ("content_filter", "length"):
        raise DraftError(f"Parley stopped: {choice.finish_reason}")
    try:
        body = (json.loads(choice.message.content).get("body") or "").strip()
    except (TypeError, json.JSONDecodeError):
        raise DraftError("not valid JSON")
    if not body:
        raise DraftError("empty draft")
    return body


def draft_reply(proposal, service=None):
    """Create the Gmail draft for an approved reply proposal. Returns the draft ID.

    Raises AlreadyAnswered if I replied in Gmail meanwhile, DraftError if Parley failed.
    """
    service = service or gmail_client.get_service()
    thread = gmail_client.get_thread(service, proposal["thread_id"])
    original = message_to_answer(thread)
    body = write_body(thread, proposal)
    draft_id = gmail_client.create_draft(service, encode(build_reply(original, body)), proposal["thread_id"])
    log.info("proposal %s: draft %s saved in thread %s", proposal.get("id"), draft_id, proposal["thread_id"])
    return draft_id


if __name__ == "__main__":
    # Read-only check: shows the headers a reply WOULD get. Creates nothing, calls no LLM.
    if len(sys.argv) != 2:
        sys.exit("Usage: uv run python -m butler.replies <thread_id>")
    thread = gmail_client.get_thread(gmail_client.get_service(), sys.argv[1])
    try:
        original = message_to_answer(thread)
    except AlreadyAnswered:
        sys.exit("The newest message in this thread is yours: nothing to answer.")
    reply = build_reply(original, "(body not written in this test)")
    for name in ("To", "Subject", "In-Reply-To", "References"):
        print(f"{name}: {reply[name]}")
