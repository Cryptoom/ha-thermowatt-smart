"""The optional cap on manual setpoints sent from Home Assistant."""
from __future__ import annotations

import asyncio
import datetime

import pytest
import voluptuous as vol

SERIAL = "S1"


class Client:
    def __init__(self, total: int = 0) -> None:
        self.total = total
        self.sent: list[tuple] = []

    def request_counts(self) -> dict[str, int]:
        return {"total": self.total}

    def set_temperature(self, serial, temp) -> None:
        self.sent.append(("temperature", serial, temp))

    def set_mode(self, serial, mode, setpoint=None) -> None:
        self.sent.append(("mode", serial, mode, setpoint))


class Hass:
    async def async_add_executor_job(self, func, *args):
        return func(*args)


class Entry:
    def __init__(self, options: dict) -> None:
        self.options = options


class Coordinator:
    def __init__(self, status: dict, options: dict, client: Client) -> None:
        self.data = {SERIAL: status}
        self.devices = {SERIAL: "Heater"}
        self.device_types = {}
        self.rate_limited = False
        self.client = client
        self.config_entry = Entry(options)
        self.expected: list[tuple] = []
        self.holiday_until: dict = {}

    def command_refusal(self, command):
        return None

    def command_slot(self, serial):
        return None

    def claim_event(self, serial):
        return None

    def release_event(self, serial, previous):
        pass

    def deferred_state(self, serial):
        return [], None

    def async_dropped_notice_clear(self):
        pass

    def default_holiday_end(self):
        return datetime.date(2026, 12, 24)

    def holiday_end_for(self, serial):
        return self.holiday_until.get(serial)

    def send_command(self, command, func, *args):
        func(*args)
        return None

    def async_update_quota_state(self):
        pass

    def async_expect_command(self, serial, changes):
        self.expected.append((serial, dict(changes)))


def heater(water_heater, *, options=None, client=None, **status):
    reading = {"Cmd": "9", "T_SetPoint": "55", "T_set_min": "20", "T_set_max": "70", **status}
    entity = water_heater.ThermowattWaterHeater(
        Coordinator(reading, options or {}, client or Client()), SERIAL
    )
    entity.hass = Hass()
    return entity


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        ({}, 70),  # no cap: the heater's own limit
        ({"max_setpoint": 60}, 60),
        ({"max_setpoint": 60.0}, 60),
        ({"max_setpoint": 80}, 70),  # a cap above the heater's limit changes nothing
        ({"max_setpoint": 10}, 20),  # never below the minimum
    ],
)
def test_highest_temperature_offered(water_heater, options, expected):
    assert heater(water_heater, options=options).max_temp == expected


def test_heater_without_its_own_limit_still_gets_the_cap(water_heater):
    entity = heater(water_heater, options={"max_setpoint": 60}, T_set_max=None)
    assert entity.max_temp == 60


def test_setting_a_temperature_above_the_cap_is_refused(water_heater):
    client = Client()
    entity = heater(water_heater, options={"max_setpoint": 60}, client=client)

    with pytest.raises(Exception) as raised:
        asyncio.run(entity.async_set_temperature(temperature=61))

    assert type(raised.value).__name__ == "_ServiceValidationError"
    assert client.sent == []


def test_setting_a_temperature_at_the_cap_is_sent(water_heater):
    client = Client()
    entity = heater(water_heater, options={"max_setpoint": 60}, client=client)

    asyncio.run(entity.async_set_temperature(temperature=60))

    assert client.sent == [("temperature", SERIAL, 60)]


def test_without_a_cap_the_heater_limit_applies(water_heater):
    client = Client()
    entity = heater(water_heater, client=client)

    asyncio.run(entity.async_set_temperature(temperature=70))

    assert client.sent == [("temperature", SERIAL, 70)]


def test_switching_to_manual_sends_the_cap_when_the_heater_setpoint_is_higher(water_heater):
    client = Client()
    entity = heater(water_heater, options={"max_setpoint": 60}, client=client, Cmd="17", T_SetPoint="70")

    asyncio.run(entity.async_set_operation_mode("manual"))

    assert client.sent == [("mode", SERIAL, "manual", 60)]
    assert entity.status["T_SetPoint"] == "60"


def test_switching_to_manual_keeps_a_setpoint_below_the_cap(water_heater):
    client = Client()
    entity = heater(water_heater, options={"max_setpoint": 60}, client=client, Cmd="17", T_SetPoint="50")

    asyncio.run(entity.async_set_operation_mode("manual"))

    assert client.sent == [("mode", SERIAL, "manual", 50)]


def test_switching_to_manual_without_a_cap_sends_the_heater_setpoint(water_heater):
    client = Client()
    entity = heater(water_heater, client=client, Cmd="17", T_SetPoint="70")

    asyncio.run(entity.async_set_operation_mode("manual"))

    assert client.sent == [("mode", SERIAL, "manual", 70)]


def test_other_modes_are_sent_unchanged(water_heater):
    client = Client()
    entity = heater(water_heater, options={"max_setpoint": 60}, client=client, T_SetPoint="70")

    asyncio.run(entity.async_set_operation_mode("auto"))

    assert client.sent == [("mode", SERIAL, "auto", 70)]


# ------------------------------------------------------------------ options form


class Entries:
    def __init__(self, options: dict) -> None:
        self.entry = Entry(options)

    def async_get_entry(self, entry_id):
        return self.entry


class FlowHass:
    def __init__(self, options: dict) -> None:
        self.config_entries = Entries(options)


def options_form(config_flow, saved: dict) -> vol.Schema:
    flow = config_flow.ThermowattOptionsFlow()
    flow.hass = FlowHass(saved)
    return asyncio.run(flow.async_step_init(None))["data_schema"]


def test_options_form_saves_no_cap_when_the_field_is_empty(config_flow):
    form = options_form(config_flow, {"max_setpoint": 60})

    saved = form({"element_kw": 3.0, "poll_interval": 600})

    assert "max_setpoint" not in saved
    assert saved["element_kw"] == 3.0 and saved["poll_interval"] == 600


def test_options_form_accepts_a_cap(config_flow):
    form = options_form(config_flow, {})

    assert form({"element_kw": 3.0, "poll_interval": 600, "max_setpoint": "60"})["max_setpoint"] == 60


def test_options_form_refuses_a_cap_below_the_lowest_temperature(config_flow):
    form = options_form(config_flow, {})

    with pytest.raises(vol.Invalid):
        form({"element_kw": 3.0, "poll_interval": 600, "max_setpoint": 19})


def test_options_form_shows_the_saved_cap(config_flow):
    form = options_form(config_flow, {"max_setpoint": 60})

    shown = {str(key): key.description for key in form.schema}
    assert shown["max_setpoint"] == {"suggested_value": 60}


def test_options_form_suggests_nothing_without_a_saved_cap(config_flow):
    form = options_form(config_flow, {})

    shown = {str(key): key.description for key in form.schema}
    assert shown["max_setpoint"] is None


def test_a_cap_below_the_heater_minimum_becomes_that_minimum(water_heater):
    client = Client()
    entity = heater(
        water_heater, options={"max_setpoint": 35}, client=client, Cmd="17", T_SetPoint="70", T_set_min="40"
    )

    asyncio.run(entity.async_set_operation_mode("manual"))

    assert entity.max_temp == 40
    assert client.sent == [("mode", SERIAL, "manual", 40)]


def test_an_accepted_mode_change_is_handed_to_the_coordinator_for_confirmation(water_heater):
    entity = heater(water_heater)

    asyncio.run(entity.async_set_operation_mode("holiday"))

    assert entity.coordinator.expected == [(SERIAL, {"Cmd": "65"})]


def test_an_accepted_temperature_change_is_handed_to_the_coordinator_for_confirmation(water_heater):
    entity = heater(water_heater)

    asyncio.run(entity.async_set_temperature(temperature=50))

    assert entity.coordinator.expected == [(SERIAL, {"Cmd": "9", "T_SetPoint": "50", "T_dsrd": "50"})]


def test_a_refused_command_is_not_expected_to_show_up(water_heater):
    entity = heater(water_heater, options={"max_setpoint": 60})

    with pytest.raises(Exception):
        asyncio.run(entity.async_set_temperature(temperature=65))

    assert entity.coordinator.expected == []
