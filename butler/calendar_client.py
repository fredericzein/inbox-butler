"""Google Calendar client: read my events and ADD new ones (primary calendar).

It never changes, moves, deletes or answers an existing event, and new events have no guests
and send no notifications (tests/test_no_send.py checks this).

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


def proposal_times(p):
    """(start, end) of an event proposal: dates for all-day, timezone-aware datetimes otherwise."""
    day = date.fromisoformat(p["date"])
    if not p.get("start_time"):
        return day, day + timedelta(days=1)  # Google's all-day end date is exclusive
    def at(hhmm):
        return datetime.combine(day, time.fromisoformat(hhmm), tzinfo=TIMEZONE)
    return at(p["start_time"]), at(p["end_time"])


def add_event(p, service=None):
    """Add an approved event proposal to my primary calendar. Returns the new event's ID.

    No guests and sendUpdates="none": nobody gets an invitation or an email.
    """
    service = service or get_service()
    start, end = proposal_times(p)
    if isinstance(start, datetime):
        when = {"start": {"dateTime": start.isoformat(), "timeZone": TIMEZONE.key},
                "end": {"dateTime": end.isoformat(), "timeZone": TIMEZONE.key}}
    else:
        when = {"start": {"date": start.isoformat()}, "end": {"date": end.isoformat()}}
    body = {
        "summary": ("Deadline: " if p["kind"] == "deadline" else "") + p["title"],
        "description": f"{p['reason']}\n\nAdded by Inbox Butler from: {p['email_link']}",
        **when,
    }
    if p.get("location"):
        body["location"] = p["location"]
    event = service.events().insert(calendarId="primary", body=body, sendUpdates="none").execute()
    return event["id"]


def get_event(event_id, service=None):
    """One of my events as a dict (read-only), or None if it was deleted."""
    from googleapiclient.errors import HttpError
    service = service or get_service()
    try:
        e = service.events().get(calendarId="primary", eventId=event_id).execute()
    except HttpError as err:
        if err.resp.status in (404, 410):
            return None
        raise
    if e.get("status") == "cancelled":
        return None
    return {"title": e.get("summary", ""), "start": e["start"], "end": e["end"],
            "has_guests": bool(e.get("attendees")), "description": e.get("description", "")}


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
