"""Todoist client: list open tasks (create/update come in later milestones).

Smoke test:  uv run python -m butler.todoist_client
"""

import os

import requests
from dotenv import load_dotenv

# Todoist's current unified API (v1). The old REST v2 has been retired.
API_URL = "https://api.todoist.com/api/v1"


def _headers():
    load_dotenv()
    return {"Authorization": f"Bearer {os.environ['TODOIST_TOKEN']}"}


def list_open_tasks():
    """Return all open (not completed) tasks as a list of dicts.

    The API returns results in pages; we follow `next_cursor` until there are no more.
    """
    tasks, cursor = [], None
    while True:
        params = {"limit": 200}
        if cursor:
            params["cursor"] = cursor
        resp = requests.get(f"{API_URL}/tasks", headers=_headers(), params=params, timeout=30)
        resp.raise_for_status()
        data = resp.json()
        tasks.extend(data["results"])
        cursor = data.get("next_cursor")
        if not cursor:
            return tasks


if __name__ == "__main__":
    tasks = list_open_tasks()
    print(f"{len(tasks)} open Todoist tasks:")
    for t in tasks:
        due = (t.get("due") or {}).get("date", "no due date")
        print(f"  - {t['content']}  ({due})")
