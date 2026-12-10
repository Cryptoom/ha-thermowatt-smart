"""Commands are limited in two steps as the daily request quota fills up."""
from __future__ import annotations

import asyncio
import time

import pytest

from conftest import load_full
from test_coordinator import Entry, Hass as CoordinatorHass
from test_setpoint_cap import SERIAL, Client

DEVICES = [{"seriale": SERIAL, "nome": "Heater", "type": "TMEC"}]


def heater(integration, *, total=0, options=None, devices=DEVICES):
    """The real water heater on the real coordinator, with a counting client stub."""
    water_heater = load_full("water_heater")
    client = Client(total=total)
    client.tokens = ("a", "r")
    coordinator = integration.ThermowattCoordinator(
        CoordinatorHass(), Entry(options), client, devices, store=None
    )
    coordinator.data = {SERIAL: {"Cmd": "9", "T_SetPoint": "55", "T_set_min": "20", "T_set_max": "70"}}
    entity = water_heater.ThermowattWaterHeater(coordinator, SERIAL)
    entity.hass = CoordinatorHass()
    return entity, client


def refused(coroutine) -> Exception:
    with pytest.raises(Exception) as raised:
        asyncio.run(coroutine)
    assert type(raised.value).__name__ == "_HomeAssistantError"
    return raised.value


def test_every_command_goes_out_below_the_soft_lock(integration):
    entity, client = heater(integration, total=389)

    asyncio.run(entity.async_set_temperature(temperature=50))
    asyncio.run(entity.async_set_operation_mode("eco"))
    asyncio.run(entity.async_set_operation_mode("holiday"))

    assert [sent[0] for sent in client.sent] == ["temperature", "mode", "mode"]


@pytest.mark.parametrize("mode", ["auto", "off"])
def test_the_soft_lock_still_lets_auto_and_off_through(integration, mode):
    entity, client = heater(integration, total=390)

    asyncio.run(entity.async_set_operation_mode(mode))

    assert client.sent == [("mode", SERIAL, mode, 55)]


@pytest.mark.parametrize("mode", ["eco", "holiday", "manual"])
def test_the_soft_lock_refuses_the_other_modes(integration, mode):
    entity, client = heater(integration, total=395)

    error = refused(entity.async_set_operation_mode(mode))

    assert "395" in str(error)
    assert client.sent == []
    # Nothing was accepted, so nothing is shown as changed.
    assert entity.status["Cmd"] == "9"


def test_the_soft_lock_refuses_a_temperature_change(integration):
    entity, client = heater(integration, total=390)

    refused(entity.async_set_temperature(temperature=50))

    assert client.sent == []
    assert entity.status["T_SetPoint"] == "55"


@pytest.mark.parametrize("mode", ["auto", "off", "eco"])
def test_the_hard_lock_refuses_every_command(integration, mode):
    entity, client = heater(integration, total=400)

    error = refused(entity.async_set_operation_mode(mode))

    assert "400" in str(error)
    assert client.sent == []


def test_the_hard_lock_refuses_a_temperature_change(integration):
    entity, client = heater(integration, total=430)

    refused(entity.async_set_temperature(temperature=50))

    assert client.sent == []


def test_a_rate_limited_account_refuses_without_counting(integration):
    class NoCounting(Client):
        def request_counts(self):
            raise AssertionError("not needed while rate limited")

    entity, client = heater(integration)
    entity.coordinator.client = NoCounting()
    entity.coordinator.rate_limited = True

    refused(entity.async_set_operation_mode("auto"))

    assert entity.coordinator.client.sent == []


def test_the_locks_follow_the_configured_thresholds(integration):
    options = {"quota_warn": 10, "quota_soft": 20, "quota_hard": 30}
    entity, client = heater(integration, total=20, options=options)

    refused(entity.async_set_operation_mode("eco"))
    asyncio.run(entity.async_set_operation_mode("auto"))
    client.total = 30
    refused(entity.async_set_operation_mode("auto"))


def test_the_locks_scale_with_the_number_of_heaters(integration):
    two = DEVICES + [{"seriale": "S2", "nome": "Second", "type": "TMEC"}]
    entity, client = heater(integration, total=779, devices=two)

    asyncio.run(entity.async_set_operation_mode("eco"))

    client.total = 780
    refused(entity.async_set_operation_mode("eco"))
    client.total = 800
    refused(entity.async_set_operation_mode("auto"))


def test_a_command_that_crosses_a_lock_updates_the_repairs_issue(integration, ha):
    entity, client = heater(integration, total=389)

    asyncio.run(entity.async_set_operation_mode("eco"))
    client.total = 390
    asyncio.run(entity.async_set_operation_mode("auto"))

    assert ha.issues["quota_E1"]["translation_key"] == "quota_soft"


def test_default_thresholds_leave_room_for_a_day_of_polls_at_the_default_interval(const):
    # 86400 / 300 = 288 status polls plus about 48 token renewals a day must
    # stay below the warning, or normal polling alone would raise it.
    polls_and_renewals = 86400 // const.DEFAULT_POLL_INTERVAL + 48
    assert polls_and_renewals < const.DEFAULT_QUOTA_WARN < const.DEFAULT_QUOTA_SOFT
    assert const.DEFAULT_QUOTA_SOFT <= const.DEFAULT_QUOTA_HARD < 469
