"""How the client reads the cloud's error replies: daily limit and an offline heater."""
from __future__ import annotations

import pytest

from test_api_refresh import READING, Reply, Session, client_with

DAILY = {"success": False, "error": "Daily request limit exceeded"}
OFFLINE = {"success": False, "error": "Water heater not found, check the Wi-Fi connection"}


def test_a_daily_limit_reply_in_a_200_body_is_a_daily_rate_limit(api):
    client = client_with(api, Session(status=[Reply(200, DAILY)]))

    with pytest.raises(api.ThermowattRateLimitError) as raised:
        client.get_status("serial")

    assert raised.value.daily is True


def test_the_daily_limit_check_ignores_letter_case(api):
    body = {"success": False, "error": "DAILY REQUEST LIMIT EXCEEDED"}
    client = client_with(api, Session(status=[Reply(200, body)]))

    with pytest.raises(api.ThermowattRateLimitError):
        client.get_status("serial")


def test_a_daily_limit_reply_to_a_command_is_a_daily_rate_limit(api):
    client = client_with(api, Session(auto=[Reply(200, DAILY)]))

    with pytest.raises(api.ThermowattRateLimitError) as raised:
        client.set_mode("serial", "auto")

    assert raised.value.daily is True


def test_http_429_is_a_rate_limit_but_not_a_daily_one(api):
    client = client_with(api, Session(status=[Reply(429, headers={"Retry-After": "30"})]))

    with pytest.raises(api.ThermowattRateLimitError) as raised:
        client.get_status("serial")

    assert raised.value.daily is False
    assert raised.value.retry_after == 30


def test_another_refusal_is_a_plain_api_error(api):
    body = {"success": False, "error": "Something else"}
    client = client_with(api, Session(status=[Reply(200, body)]))

    with pytest.raises(api.ThermowattApiError) as raised:
        client.get_status("serial")

    assert not isinstance(raised.value, (api.ThermowattRateLimitError, api.ThermowattDeviceOfflineError))


def test_a_heater_that_is_not_found_is_an_offline_heater(api):
    client = client_with(api, Session(status=[Reply(200, OFFLINE)]))

    with pytest.raises(api.ThermowattDeviceOfflineError) as raised:
        client.get_status("serial")

    assert isinstance(raised.value, api.ThermowattApiError)
    assert "Wi-Fi" in str(raised.value)


def test_the_offline_check_ignores_letter_case(api):
    body = {"success": False, "error": "WATER HEATER NOT FOUND, check the Wi-Fi connection"}
    client = client_with(api, Session(status=[Reply(200, body)]))

    with pytest.raises(api.ThermowattDeviceOfflineError):
        client.get_status("serial")


def test_a_command_to_an_offline_heater_fails_as_offline_too(api):
    client = client_with(api, Session(auto=[Reply(200, OFFLINE)]))

    with pytest.raises(api.ThermowattDeviceOfflineError):
        client.set_mode("serial", "auto")


def test_an_offline_reply_does_not_refill_the_refresh_budget(api):
    session = Session(status=[Reply(200, OFFLINE)])
    client = client_with(api, session)
    assert client._refresh_fault_budget == 0

    with pytest.raises(api.ThermowattDeviceOfflineError):
        client.get_status("serial")

    assert client._refresh_fault_budget == 0


def test_an_offline_reply_is_still_counted_as_a_request(api):
    client = client_with(api, Session(status=[Reply(200, OFFLINE)]))

    with pytest.raises(api.ThermowattDeviceOfflineError):
        client.get_status("serial")

    assert client.request_counts()["status"] == 1
