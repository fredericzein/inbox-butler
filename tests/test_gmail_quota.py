"""Gmail's per-minute limit: reads wait for the minute to reset instead of failing the session.

No real Gmail and no real waiting (time.sleep is faked).
Run:  uv run pytest
"""

import httplib2
import pytest
from googleapiclient.errors import HttpError

from butler import gmail_client

RATE_LIMIT = b'{"error": {"errors": [{"reason": "rateLimitExceeded"}]}}'


def error(status, content=RATE_LIMIT):
    return HttpError(httplib2.Response({"status": status}), content)


class FakeRequest:
    """Fails with the given errors first, then answers."""

    def __init__(self, *errors):
        self.errors, self.calls = list(errors), 0

    def execute(self, num_retries=0):
        self.calls += 1
        if self.errors:
            raise self.errors.pop(0)
        return {"ok": True}


@pytest.fixture
def sleeps(monkeypatch):
    waited = []
    monkeypatch.setattr(gmail_client.time, "sleep", waited.append)
    return waited


def test_waits_a_minute_and_carries_on(sleeps):
    request = FakeRequest(error(403), error(429))
    assert gmail_client._read(request) == {"ok": True}
    assert request.calls == 3 and sleeps == [60, 60]


def test_gives_up_after_three_waits(sleeps):
    request = FakeRequest(*[error(403)] * 4)
    with pytest.raises(HttpError):
        gmail_client._read(request)
    assert sleeps == [60, 60, 60]


def test_other_errors_are_not_waited_on(sleeps):
    request = FakeRequest(error(404, b"not found"))
    with pytest.raises(HttpError):
        gmail_client._read(request)
    assert request.calls == 1 and sleeps == []


def test_drafts_are_never_retried():
    # create_draft must stay a single plain execute(): a retry could save the draft twice.
    import inspect
    source = inspect.getsource(gmail_client.create_draft)
    assert "_read(" not in source and "num_retries" not in source
