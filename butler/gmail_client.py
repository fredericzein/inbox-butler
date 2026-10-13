"""Gmail client: log in with OAuth and fetch Primary-inbox emails.

Smoke test:  uv run python -m butler.gmail_client
(prints the subjects of your last 5 Primary-inbox emails, never the bodies)
"""

import base64
import html
import re
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

# Read-only access: the butler can never send, delete or change emails.
SCOPES = ["https://www.googleapis.com/auth/gmail.readonly"]

PROJECT_DIR = Path(__file__).resolve().parent.parent
CREDENTIALS_FILE = PROJECT_DIR / "credentials.json"
TOKEN_FILE = PROJECT_DIR / "token.json"

BASE_QUERY = "in:inbox category:primary"


def get_service():
    """Return an authorised Gmail API client.

    First run opens a browser for Google login and saves token.json.
    Later runs reuse token.json and refresh it silently when it expires.
    """
    creds = None
    if TOKEN_FILE.exists():
        creds = Credentials.from_authorized_user_file(str(TOKEN_FILE), SCOPES)

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            flow = InstalledAppFlow.from_client_secrets_file(str(CREDENTIALS_FILE), SCOPES)
            creds = flow.run_local_server(port=0)
        TOKEN_FILE.write_text(creds.to_json())
        TOKEN_FILE.chmod(0o600)  # only your user account can read it

    return build("gmail", "v1", credentials=creds)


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


def list_full(service, query=BASE_QUERY, max_results=15):
    """Like list_recent, but also returns the snippet and the body (trimmed to 3000 chars).

    Bodies stay in memory / local files only: never print or log them.
    """
    resp = service.users().messages().list(userId="me", q=query, maxResults=max_results).execute()
    emails = []
    for ref in resp.get("messages", []):
        msg = service.users().messages().get(userId="me", id=ref["id"], format="full").execute()
        emails.append({
            "id": msg["id"],
            "thread_id": msg["threadId"],
            "from": _header(msg, "From"),
            "subject": _header(msg, "Subject"),
            "date": _header(msg, "Date"),
            "snippet": html.unescape(msg.get("snippet", "")),
            "body": _body_text(msg["payload"]),
        })
    return emails


def fetch_emails_since(service, since: datetime, max_results=100):
    """Return Primary-inbox emails received after `since` (metadata only for now).

    Gmail's `after:` accepts a Unix timestamp in seconds.
    Bodies will be added in Milestone 2 when the extractor needs them.
    """
    query = f"{BASE_QUERY} after:{int(since.timestamp())}"
    return list_recent(service, query=query, max_results=max_results)


if __name__ == "__main__":
    service = get_service()
    emails = list_recent(service, max_results=5)
    print(f"Last {len(emails)} Primary-inbox emails:")
    for e in emails:
        print(f"  - {e['subject'] or '(no subject)'}")
