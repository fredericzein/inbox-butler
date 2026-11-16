"""Google Calendar client: read my events (primary calendar). Read-only for now.

Adding events arrives in M4. This module must never change, move or answer an existing event.

Smoke test:  uv run python -m butler.calendar_client   (prints today's events)
"""

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from googleapiclient.discovery import build

from butler.google_auth import get_credentials

TIMEZONE = ZoneInfo("America/New_York")


def get_service():
    return build("calendar", "v3", credentials=get_credentials())


def _parse(when):
    """Google gives either {"dateTime": "...T09:00:00-05:00"} or {"date": "2026-11-16"} (all-day)."""
    if "dateTime" in when:
        return datetime.fromisoformat(when["dateTime"]).astimezone(TIMEZONE)
    return date.fromisoformat(when["date"])


def _declined_by_me(event):
    return any(a.get("self") and a.get("responseStatus") == "declined"
               for a in event.get("attendees", []))


def events_between(start: datetime, end: datetime, service=None):
    """My events overlapping [start, end), oldest first, as small dicts.

    Recurring events come back as single occurrences. Events I declined are left out.
    Each dict: {id, title, start, end, all_day, location}. For all-day events start/end
    are dates (end is exclusive, as in Google), otherwise timezone-aware datetimes.
    """
    service = service or get_service()
    events, page = [], None
    while True:
        resp = service.events().list(
            calendarId="primary", timeMin=start.isoformat(), timeMax=end.isoformat(),
            singleEvents=True, orderBy="startTime", maxResults=250, pageToken=page,
        ).execute()
        for e in resp.get("items", []):
            if _declined_by_me(e):
                continue
            events.append({
                "id": e["id"],
                "title": e.get("summary") or "(no title)",
                "start": _parse(e["start"]),
                "end": _parse(e["end"]),
                "all_day": "date" in e["start"],
                "location": e.get("location"),
            })
        page = resp.get("nextPageToken")
        if not page:
            return events


def events_on(day: date, service=None):
    """My events on this day (local time, America/New_York)."""
    start = datetime.combine(day, time.min, tzinfo=TIMEZONE)
    return events_between(start, start + timedelta(days=1), service=service)


def format_time(event):
    """'09:00–10:30' or 'All day'."""
    if event["all_day"]:
        return "All day"
    return f"{event['start']:%H:%M}–{event['end']:%H:%M}"


if __name__ == "__main__":
    today = datetime.now(TIMEZONE).date()
    events = events_on(today)
    print(f"{len(events)} event(s) today ({today:%a %-d %b}):")
    for e in events:
        print(f"  - {format_time(e):<12} {e['title']}")
