"""Token refresh: what each kind of reply does to a normal request."""
from __future__ import annotations

import pytest


class Reply:
    def __init__(self, status_code: int, body=None, headers=None) -> None:
        self.status_code = status_code
        self._body = body
        self.headers = headers or {}
        self.url = "https://example.invalid"

    def json(self):
        if self._body is None:
            raise ValueError("no JSON")
        return self._body


class Session:
    """Answers each endpoint from its own queue and records what was asked."""

    def __init__(self, **replies) -> None:
        self.replies = {name: list(queue) for name, queue in replies.items()}
        self.asked: list[str] = []

    def request(self, method, url, **kwargs):
        endpoint = url.rsplit("/", 1)[-1]
        self.asked.append(endpoint)
        return self.replies[endpoint].pop(0)


TOKENS = {"result": {"accessToken": "new-access", "refreshToken": "new-refresh"}}
READING = {"result": {"T_Avg": "50"}}


def client_with(api, session):
    client = api.ThermowattClient("user@example.invalid", None, "install", "3.16", "access", "refresh")
    client.session = session
    return client


def test_expired_session_is_refreshed_and_the_request_repeated(api):
    session = Session(status=[Reply(401), Reply(200, READING)], refresh=[Reply(200, TOKENS)])
    client = client_with(api, session)

    assert client.get_status("serial") == {"T_Avg": "50"}
    assert session.asked == ["status", "refresh", "status"]
    assert client.tokens == ("new-access", "new-refresh")


@pytest.mark.parametrize("status_code", [400, 401, 403])
def test_rejected_refresh_asks_for_sign_in(api, status_code):
    session = Session(status=[Reply(401)], refresh=[Reply(status_code)])
    client = client_with(api, session)

    with pytest.raises(api.ThermowattAuthError):
        client.get_status("serial")
    assert client.tokens == ("access", "refresh")


@pytest.mark.parametrize("status_code", [500, 502, 503, 504])
def test_server_error_on_refresh_is_transient_not_a_sign_in_request(api, status_code):
    session = Session(status=[Reply(401)], refresh=[Reply(status_code)])
    client = client_with(api, session)

    with pytest.raises(api.ThermowattApiError) as raised:
        client.get_status("serial")

    # The coordinator turns ThermowattAuthError into a re-authentication
    # request and ThermowattRateLimitError into the quota backoff; a failing
    # cloud must be neither.
    assert not isinstance(raised.value, (api.ThermowattAuthError, api.ThermowattRateLimitError))
    assert session.asked == ["status", "refresh"]
    assert client.tokens == ("access", "refresh")


def test_refresh_rate_limit_still_backs_off(api):
    session = Session(status=[Reply(401)], refresh=[Reply(429, headers={"Retry-After": "30"})])
    client = client_with(api, session)

    with pytest.raises(api.ThermowattRateLimitError) as raised:
        client.get_status("serial")
    assert raised.value.retry_after == 30


def test_refresh_refused_in_a_200_body_asks_for_sign_in(api):
    refused = Reply(200, {"success": False, "error": "Invalid refresh token"})
    session = Session(status=[Reply(401)], refresh=[refused])
    client = client_with(api, session)

    with pytest.raises(api.ThermowattAuthError):
        client.get_status("serial")
