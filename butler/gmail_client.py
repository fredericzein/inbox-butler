"""Gmail client: log in with OAuth and fetch Primary-inbox emails.

Smoke test:  uv run python -m butler.gmail_client
(prints the subjects of your last 5 Primary-inbox emails, never the bodies)
"""

import base64
import logging
import html
import re
import time
from datetime import datetime
from html.parser import HTMLParser

from googleapiclient.discovery import build

from butler.google_auth import get_credentials

# This module only READS email. Reply drafts arrive in M3; nothing here may ever send.
BASE_QUERY = "in:inbox category:primary"

# Read requests are retried up to 5 times, with growing pauses, when Google answers "too many
# requests" (rate limit) or has a hiccup. Drafts are NOT retried: a retry could create two.
RETRIES = 5
# Gmail's limit is counted per minute. If it's still "too many" after those retries, we wait
# for the minute to reset and carry on (at most 3 times), instead of failing the whole session.
QUOTA_WAIT_SECONDS = 60
QUOTA_WAITS = 3
# A short pause between full emails keeps a big catch-up (a week of mail) under the limit.
PAUSE_BETWEEN_EMAILS = 0.2

log = logging.getLogger(__name__)


def _is_rate_limit(error):
    return error.resp.status in (403, 429) and b"rateLimitExceeded" in (error.content or b"")


def _read(request):
    """Run a READ request: retried on hiccups, and if Gmail's per-minute limit is hit, wait a
    minute and try again. Never used for drafts (a retry there could create two)."""
    from googleapiclient.errors import HttpError
    for attempt in range(QUOTA_WAITS + 1):
        try:
            return request.execute(num_retries=RETRIES)
        except HttpError as e:
            if not _is_rate_limit(e) or attempt == QUOTA_WAITS:
                raise
            log.warning("Gmail's per-minute limit reached: waiting %ds, then continuing", QUOTA_WAIT_SECONDS)
            time.sleep(QUOTA_WAIT_SECONDS)


def get_service():
    """Return an authorised Gmail API client (login: see butler/google_auth.py)."""
    return build("gmail", "v1", credentials=get_credentials())


def _header(message, name):
    for h in message["payload"].get("headers", []):
        if h["name"].lower() == name.lower():
            return h["value"]
    return ""


def list_recent(service, query=BASE_QUERY, max_results=5):
    """Return the newest emails matching `query` as small dicts (metadata only, no body)."""
    resp = service.users().messages().list(userId="me", q=query, maxResults=max_results).execute()
    emails = []
    for ref in resp.get("messages", []):
        msg = (
            service.users()
            .messages()
            .get(userId="me", id=ref["id"], format="metadata",
                 metadataHeaders=["Subject", "From", "Date"])
            .execute()
        )
        emails.append({
            "id": msg["id"],
            "thread_id": msg["threadId"],
            "from": _header(msg, "From"),
            "subject": _header(msg, "Subject"),
            "date": _header(msg, "Date"),
        })
    return emails


class _TextFromHTML(HTMLParser):
    """Collect the visible text of an HTML email, skipping <style> and <script>."""

    def __init__(self):
        super().__init__()
        self.parts, self._skip = [], False

    def handle_starttag(self, tag, attrs):
        if tag in ("style", "script"):
            self._skip = True
        elif tag in ("br", "p", "div", "tr", "li"):
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("style", "script"):
            self._skip = False

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)


def _decode(part):
    data = part.get("body", {}).get("data", "")
    return base64.urlsafe_b64decode(data).decode("utf-8", errors="replace") if data else ""


def _find_part(payload, mime_type):
    """Depth-first search for the first part with this MIME type (emails nest parts)."""
    if payload.get("mimeType") == mime_type and payload.get("body", {}).get("data"):
        return payload
    for sub in payload.get("parts", []):
        found = _find_part(sub, mime_type)
        if found:
            return found
    return None


def _body_text(payload, max_chars=3000):
    """Return the email's text: plain-text part if there is one, else HTML with tags stripped."""
    part = _find_part(payload, "text/plain")
    if part:
        text = _decode(part)
    else:
        part = _find_part(payload, "text/html")
        if not part:
            return ""
        parser = _TextFromHTML()
        parser.feed(_decode(part))
        text = "".join(parser.parts)
    # Collapse the runs of blank lines and spaces that HTML emails are full of.
    text = re.sub(r"[ \t\xa0]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n\n", text).strip()
    return text[:max_chars]


def _message_ids(service, query, limit):
    """IDs of the newest emails matching `query`, following Gmail's pages, at most `limit`.
    Returns (ids, more): `more` is True if there were even more than `limit`."""
    ids, page = [], None
    while True:
        resp = _read(service.users().messages().list(
            userId="me", q=query, maxResults=min(limit, 500), pageToken=page,
        ))
        ids += [ref["id"] for ref in resp.get("messages", [])]
        page = resp.get("nextPageToken")
        if len(ids) >= limit or not page:
            return ids[:limit], bool(page) or len(ids) > limit


def list_full(service, query=BASE_QUERY, max_results=15):
    """Like list_recent, but also returns the snippet and the body (trimmed to 3000 chars).

    Bodies stay in memory / local files only: never print or log them.
    """
    ids, more = _message_ids(service, query, max_results)
    if more:
        log.warning("more than %d emails match; only the newest %d are processed", max_results, max_results)
    me = my_address(service)
    emails = []
    for message_id in ids:
        time.sleep(PAUSE_BETWEEN_EMAILS)
        msg = _read(service.users().messages().get(userId="me", id=message_id, format="full"))
        mailing_list = bool(_header(msg, "List-Unsubscribe"))
        emails.append({
            "id": msg["id"],
            "thread_id": msg["threadId"],
            "from": _header(msg, "From"),
            "subject": _header(msg, "Subject"),
            "date": _header(msg, "Date"),
            "snippet": html.unescape(msg.get("snippet", "")),
            "body": _body_text(msg["payload"]),
            # Signals for the replies section (M3), worked out in code, not by the LLM:
            "list_unsubscribe": mailing_list,
            "addressed": _addressed(msg, me),                  # "to", "cc" or "other"
            # Newest message in the thread is mine? Mailing lists never get a reply anyway,
            # so we skip this extra request for them (it counts double in Google's quota).
            "answered": False if mailing_list else thread_answered(service, msg["threadId"]),
        })
    return emails


# ---------- Reply helpers (M3). Reading, plus creating DRAFTS. Never sending. ----------

_my_address = None


def my_address(service):
    """The Gmail address we're logged in as (asked once, then remembered)."""
    global _my_address
    if _my_address is None:
        _my_address = _read(service.users().getProfile(userId="me"))["emailAddress"].lower()
    return _my_address


def _addressed(msg, me):
    """Was this email sent To me, only Cc'd to me, or neither (Bcc, a list, an alias)?"""
    if me in _header(msg, "To").lower():
        return "to"
    if me in _header(msg, "Cc").lower():
        return "cc"
    return "other"


def thread_answered(service, thread_id):
    """True if the newest message in the thread is one I sent (so it's already answered)."""
    thread = _read(service.users().threads().get(userId="me", id=thread_id, format="minimal"))
    newest = thread["messages"][-1]  # Gmail lists a thread's messages oldest first
    return "SENT" in newest.get("labelIds", [])


def get_thread(service, thread_id):
    """All messages in a thread, oldest first, with the headers a reply needs and the body.

    Bodies stay in memory only: never print or log them.
    """
    thread = _read(service.users().threads().get(userId="me", id=thread_id, format="full"))
    messages = []
    for msg in thread["messages"]:
        messages.append({
            "id": msg["id"],
            "labels": msg.get("labelIds", []),
            "from": _header(msg, "From"),
            "to": _header(msg, "To"),
            "cc": _header(msg, "Cc"),
            "internal_date": int(msg.get("internalDate", 0)),  # when Gmail got it, in ms since 1970
            "reply_to": _header(msg, "Reply-To"),
            "subject": _header(msg, "Subject"),
            "date": _header(msg, "Date"),
            "message_id": _header(msg, "Message-ID"),
            "references": _header(msg, "References"),
            "body": _body_text(msg["payload"]),
        })
    return messages


def create_draft(service, raw_message, thread_id):
    """Save a DRAFT in the given thread and return its draft ID. It is not sent: I send it
    myself from Gmail. (There is deliberately no function here that sends anything.)"""
    body = {"message": {"raw": raw_message, "threadId": thread_id}}
    return service.users().drafts().create(userId="me", body=body).execute()["id"]


# ---------- Follow-ups (M7): read-only look at my Sent folder ----------

def sent_messages(service, after: datetime, before: datetime, limit=100):
    """(message ID, thread ID) of messages I sent between `after` and `before`, newest first.
    One request: Gmail's list already includes each message's thread ID."""
    query = f"in:sent after:{int(after.timestamp())} before:{int(before.timestamp())}"
    resp = _read(service.users().messages().list(userId="me", q=query, maxResults=limit))
    return [(ref["id"], ref["threadId"]) for ref in resp.get("messages", [])]


# ---------- Read-only checks for the trial report (M6) ----------

def draft_thread(service, draft_id):
    """The thread a draft sits in, or None if the draft is gone (sent by me, or deleted)."""
    from googleapiclient.errors import HttpError
    try:
        d = _read(service.users().drafts().get(userId="me", id=draft_id, format="minimal"))
    except HttpError as e:
        if e.resp.status == 404:
            return None
        raise
    return d["message"]["threadId"]


def thread_labels(service, thread_id):
    """Each message's labels in a thread, oldest first (e.g. to see a SENT message after a draft)."""
    thread = _read(service.users().threads().get(userId="me", id=thread_id, format="minimal"))
    return [m.get("labelIds", []) for m in thread["messages"]]


def count_sent_since(service, since: datetime):
    """How many messages are in my Sent folder since `since` (all mine: the bot can't send)."""
    ids, _ = _message_ids(service, f"in:sent after:{int(since.timestamp())}", 500)
    return len(ids)


def from_and_subject(service, message_ids):
    """(sender name, subject) per email, for my own terminal only. Never stored or logged."""
    out = []
    for message_id in message_ids:
        msg = _read(service.users().messages().get(
            userId="me", id=message_id, format="metadata", metadataHeaders=["From", "Subject"],
        ))
        out.append((_header(msg, "From"), _header(msg, "Subject")))
    return out


def fetch_emails_since(service, since: datetime, max_results=300):
    """Return Primary-inbox emails received after `since`, with bodies (see list_full).

    Gmail's `after:` accepts a Unix timestamp in seconds. All pages are read (up to 300
    emails, about a month of my mail), so nothing is skipped after a long break.
    """
    query = f"{BASE_QUERY} after:{int(since.timestamp())}"
    return list_full(service, query=query, max_results=max_results)


if __name__ == "__main__":
    service = get_service()
    emails = list_recent(service, max_results=5)
    print(f"Last {len(emails)} Primary-inbox emails:")
    for e in emails:
        print(f"  - {e['subject'] or '(no subject)'}")
