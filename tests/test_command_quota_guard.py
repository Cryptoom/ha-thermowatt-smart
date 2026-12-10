"""Commands stop shortly before the daily request quota is used up."""
from __future__ import annotations

import asyncio

import pytest

from test_setpoint_cap import SERIAL, Client, heater


def refused(coroutine) -> Exception:
    with pytest.raises(Exception) as raised:
        asyncio.run(coroutine)
    assert type(raised.value).__name__ == "_HomeAssistantError"
    return raised.value


def test_commands_go_out_below_the_guard(water_heater, const):
    client = Client(total=const.COMMAND_QUOTA_GUARD - 1)
    entity = heater(water_heater, client=client)

    asyncio.run(entity.async_set_operation_mode("off"))

    assert client.sent == [("mode", SERIAL, "off", 55)]


def test_mode_change_is_refused_at_the_guard(water_heater, const):
    client = Client(total=const.COMMAND_QUOTA_GUARD)
    entity = heater(water_heater, client=client)

    error = refused(entity.async_set_operation_mode("auto"))

    assert str(const.COMMAND_QUOTA_GUARD) in str(error)
    assert client.sent == []
    # Nothing was accepted, so nothing is shown as changed.
    assert entity.status["Cmd"] == "9"


def test_temperature_change_is_refused_at_the_guard(water_heater, const):
    client = Client(total=const.COMMAND_QUOTA_GUARD + 30)
    entity = heater(water_heater, client=client)

    refused(entity.async_set_temperature(temperature=50))

    assert client.sent == []
    assert entity.status["T_SetPoint"] == "55"


def test_rate_limited_account_refuses_without_counting(water_heater):
    class NoCounting(Client):
        def request_counts(self):
            raise AssertionError("not needed while rate limited")

    client = NoCounting()
    entity = heater(water_heater, client=client)
    entity.coordinator.rate_limited = True

    refused(entity.async_set_operation_mode("auto"))

    assert client.sent == []


def test_guard_leaves_room_for_a_day_of_polls_at_the_shortest_interval(const):
    # At the shortest poll interval a day has 86400 / 240 = 360 status polls,
    # plus about 48 token renewals (the token lasts about 30 minutes). The
    # guard must sit above that, or normal polling alone would block commands,
    # and below the ~469 requests other projects saw rejected.
    polls_and_renewals = 86400 // const.MIN_POLL_INTERVAL + 48
    assert polls_and_renewals < const.COMMAND_QUOTA_GUARD < 469


def test_guard_scales_with_the_number_of_heaters(water_heater, const):
    # Two heaters at 300 s already send more polls a day than the guard for
    # one; the guard must not be what blocks such an account.
    client = Client(total=const.COMMAND_QUOTA_GUARD * 2 - 1)
    entity = heater(water_heater, client=client)
    entity.coordinator.devices["S2"] = "Second heater"

    asyncio.run(entity.async_set_operation_mode("off"))
    assert client.sent == [("mode", SERIAL, "off", 55)]

    client.total = const.COMMAND_QUOTA_GUARD * 2
    refused(entity.async_set_operation_mode("auto"))
