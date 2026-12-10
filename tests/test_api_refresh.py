"""Token refresh: what each kind of reply does to a normal request."""
from __future__ import annotations

import base64
import json
import time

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


def proven(api, session):
    """A client whose session has worked once: one good request first."""
    session.replies["status"].insert(0, Reply(200, READING))
    client = client_with(api, session)
    client.get_status("serial")
    session.asked.clear()
    return client


def expiring_token(seconds: float) -> str:
    payload = base64.urlsafe_b64encode(json.dumps({"exp": time.time() + seconds}).encode())
    return f"header.{payload.decode().rstrip('=')}.signature"


@pytest.mark.parametrize("status_code", [500, 502, 503, 504])
def test_server_error_on_refresh_is_transient_not_a_sign_in_request(api, status_code):
    session = Session(status=[Reply(401)], refresh=[Reply(status_code)])
    client = proven(api, session)

    with pytest.raises(api.ThermowattApiError) as raised:
        client.get_status("serial")

    # The coordinator turns ThermowattAuthError into a re-authentication
    # request and ThermowattRateLimitError into the quota backoff; a failing
    # cloud must be neither.
    assert not isinstance(raised.value, (api.ThermowattAuthError, api.ThermowattRateLimitError))
    assert session.asked == ["status", "refresh"]
    assert client.tokens == ("access", "refresh")


def test_server_error_on_refresh_right_after_a_restart_asks_for_sign_in(api):
    # A new client has not seen the session work. Setup is retried by Home
    # Assistant for as long as it fails, so here a failing refresh must end
    # in a sign-in request, not in a retry loop that spends the quota.
    session = Session(status=[Reply(401)], refresh=[Reply(503)])
    client = client_with(api, session)

    with pytest.raises(api.ThermowattAuthError):
        client.get_status("serial")


def test_server_errors_on_refresh_stop_being_transient_after_the_budget(api):
    budget = api._REFRESH_SERVER_ERROR_BUDGET
    session = Session(status=[Reply(401)] * (budget + 1), refresh=[Reply(503)] * (budget + 1))
    client = proven(api, session)

    for _ in range(budget):
        with pytest.raises(api.ThermowattApiError) as raised:
            client.get_status("serial")
        assert not isinstance(raised.value, api.ThermowattAuthError)
    with pytest.raises(api.ThermowattAuthError):
        client.get_status("serial")


def test_a_good_request_refills_the_budget(api):
    budget = api._REFRESH_SERVER_ERROR_BUDGET
    faults = [Reply(401)] * budget + [Reply(200, READING), Reply(401)]
    session = Session(status=faults, refresh=[Reply(503)] * (budget + 1))
    client = proven(api, session)

    for _ in range(budget):
        with pytest.raises(api.ThermowattApiError):
            client.get_status("serial")
    client.get_status("serial")
    with pytest.raises(api.ThermowattApiError) as raised:
        client.get_status("serial")
    assert not isinstance(raised.value, api.ThermowattAuthError)


def test_server_error_on_early_refresh_goes_ahead_with_the_valid_token(api):
    session = Session(status=[Reply(200, READING)], refresh=[Reply(503)])
    client = proven(api, session)
    client._access_token = expiring_token(30)

    assert client.get_status("serial") == {"T_Avg": "50"}
    assert session.asked == ["refresh", "status"]


def test_rate_limit_on_early_refresh_sends_nothing_more(api):
    session = Session(status=[Reply(200, READING)], refresh=[Reply(429)])
    client = proven(api, session)
    client._access_token = expiring_token(30)

    with pytest.raises(api.ThermowattRateLimitError):
        client.get_status("serial")
    assert session.asked == ["refresh"]


def test_early_refresh_is_not_repeated_within_its_spacing(api):
    session = Session(status=[Reply(200, READING), Reply(200, READING)], refresh=[Reply(503)])
    client = proven(api, session)
    client._access_token = expiring_token(30)

    client.get_status("serial")
    client.get_status("serial")

    assert session.asked == ["refresh", "status", "status"]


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


def test_reading_the_heater_list_does_not_earn_patience(api):
    # Setup reads the heater list first. If that works but the first status
    # poll meets a 401 and a failing refresh, setup must still end in a
    # sign-in request rather than being retried.
    session = Session(status=[Reply(401)], refresh=[Reply(503)])
    session.replies["user-info"] = [Reply(200, {"result": {"termostati": []}})]
    client = client_with(api, session)
    client.list_devices()

    with pytest.raises(api.ThermowattAuthError):
        client.get_status("serial")


def test_a_failed_status_request_does_not_refill_the_budget(api):
    budget = api._REFRESH_SERVER_ERROR_BUDGET
    session = Session(status=[Reply(401)] * budget + [Reply(500), Reply(401)], refresh=[Reply(503)] * (budget + 1))
    client = proven(api, session)

    for _ in range(budget):
        with pytest.raises(api.ThermowattApiError):
            client.get_status("serial")
    with pytest.raises(api.ThermowattApiError):
        client.get_status("serial")  # HTTP 500 on /status itself
    with pytest.raises(api.ThermowattAuthError):
        client.get_status("serial")
