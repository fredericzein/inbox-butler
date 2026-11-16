"""Google login shared by Gmail and Calendar: one token.json with all the scopes we need.

Log in (or log in again after the scopes changed):
    uv run python -m butler.google_auth
A browser opens once; afterwards token.json is reused and refreshed silently.

Why these scopes:
  gmail.readonly   read emails (v1)
  gmail.compose    create reply DRAFTS (v2). Google has no "drafts only" scope, so this one
                   technically also allows sending. Our code never sends, and
                   tests/test_no_send.py fails if any send call appears.
  calendar.events  read my events and add new ones (v2). Never used to change or move events.
"""

import json
from pathlib import Path

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow

SCOPES = [
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.compose",
    "https://www.googleapis.com/auth/calendar.events",
]

PROJECT_DIR = Path(__file__).resolve().parent.parent
CREDENTIALS_FILE = PROJECT_DIR / "credentials.json"
TOKEN_FILE = PROJECT_DIR / "token.json"

LOGIN_HINT = "Run: uv run python -m butler.google_auth"


class LoginNeeded(Exception):
    """token.json is missing, or was made before we needed the current scopes."""


def _granted_scopes():
    """The scopes token.json was created with (empty if there is no token yet)."""
    if not TOKEN_FILE.exists():
        return set()
    return set(json.loads(TOKEN_FILE.read_text()).get("scopes", []))


def get_credentials():
    """Return valid Google credentials, refreshing them if they expired.

    Never opens a browser by itself (the bot may run in the background): if a new login
    is needed, it raises LoginNeeded with the command to run.
    """
    missing = set(SCOPES) - _granted_scopes()
    if missing:
        raise LoginNeeded(f"token.json lacks {len(missing)} scope(s). {LOGIN_HINT}")
    creds = Credentials.from_authorized_user_file(str(TOKEN_FILE), SCOPES)
    if not creds.valid:
        if not creds.refresh_token:
            raise LoginNeeded(f"token.json can't be refreshed. {LOGIN_HINT}")
        creds.refresh(Request())
        _save(creds)
    return creds


def _save(creds):
    TOKEN_FILE.write_text(creds.to_json())
    TOKEN_FILE.chmod(0o600)  # only your user account can read it


def login():
    """Open the browser for Google login and save token.json with all SCOPES."""
    flow = InstalledAppFlow.from_client_secrets_file(str(CREDENTIALS_FILE), SCOPES)
    creds = flow.run_local_server(port=0)
    _save(creds)
    return creds


if __name__ == "__main__":
    if set(SCOPES) <= _granted_scopes():
        print("token.json already has every scope we need. Nothing to do.")
    else:
        print("Opening the browser for Google login…")
        login()
    # Print scope names only (never the token itself).
    for s in sorted(_granted_scopes()):
        print("  ✓", s.rsplit("/", 1)[-1])
