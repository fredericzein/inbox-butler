"""Todoist client: list open tasks, create a task, update a task.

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


def create_task(content, description="", due_date=None, due_string=None):
    """Create a task in the Todoist Inbox and return it as a dict.

    No project_id means Todoist puts it in the Inbox. Pass either `due_date` ("2026-11-01")
    or `due_string` (free text like "next thursday", parsed by Todoist), or neither.
    Raises requests.HTTPError if Todoist refuses (e.g. it can't understand the due_string).
    """
    body = {"content": content, "description": description}
    if due_date:
        body["due_date"] = due_date
    elif due_string:
        body["due_string"] = due_string
        body["due_lang"] = "en"
    resp = requests.post(f"{API_URL}/tasks", headers=_headers(), json=body, timeout=30)
    resp.raise_for_status()
    return resp.json()


def update_task(task_id, title=None, due_date=None):
    """Change only the given fields of an existing task and return the updated task.

    Raises requests.HTTPError if Todoist refuses (e.g. 404 if the task was deleted).
    """
    body = {}
    if title:
        body["content"] = title
    if due_date:
        body["due_date"] = due_date
    resp = requests.post(f"{API_URL}/tasks/{task_id}", headers=_headers(), json=body, timeout=30)
    resp.raise_for_status()
    return resp.json()


def get_task(task_id):
    """One task as a dict, or None if it no longer exists (deleted). Read-only."""
    resp = requests.get(f"{API_URL}/tasks/{task_id}", headers=_headers(), timeout=30)
    if resp.status_code == 404:
        return None
    resp.raise_for_status()
    return resp.json()


# The smoke test only lists tasks: it never creates or changes one.
if __name__ == "__main__":
    tasks = list_open_tasks()
    print(f"{len(tasks)} open Todoist tasks:")
    for t in tasks:
        due = (t.get("due") or {}).get("date", "no due date")
        print(f"  - {t['content']}  ({due})")
