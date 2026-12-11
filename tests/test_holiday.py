"""Holiday with an end date: the service, the mode picker's default length, leaving it."""
from __future__ import annotations

import asyncio
import datetime as dt
from types import SimpleNamespace

import pytest

from conftest import load_full
from helpers_schedule import SERIAL, Cloud, build, fill, heater, ok

TODAY = dt.date(2026, 12, 10)


def run(coroutine):
    return asyncio.run(coroutine)


def holiday_cloud():
    return Cloud({("POST", "/holiday"): [ok()], ("POST", "/auto"): [ok()], ("POST", "/eco"): [ok()]})


# ------------------------------------------------------------------ the end date


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (dt.date(2026, 12, 11), dt.date(2026, 12, 11)),  # tomorrow, the earliest
        (dt.date(2027, 2, 8), dt.date(2027, 2, 8)),  # today + 60, the latest
        ("2026-12-24", dt.date(2026, 12, 24)),
        (" 2026-12-24 ", dt.date(2026, 12, 24)),
        ("2026-12-24 18:30:00", dt.date(2026, 12, 24)),
        ("2026-12-24T18:30:00", dt.date(2026, 12, 24)),
        (dt.datetime(2026, 12, 24, 23, 59), dt.date(2026, 12, 24)),
    ],
)
def test_a_future_end_inside_the_limit_is_accepted(schedule, value, expected):
    assert schedule.resolve_holiday_end(value, TODAY) == expected


@pytest.mark.parametrize(
    "value",
    [
        dt.date(2026, 12, 10),  # today: no holiday
        dt.date(2026, 12, 9),  # yesterday
        dt.date(2025, 12, 24),  # last year
        "2026-12-10",
        "2026-12-10 23:59:00",  # today, whatever the time
        dt.datetime(2026, 12, 10, 23, 59),
    ],
)
def test_an_end_that_is_not_in_the_future_is_refused(schedule, value):
    with pytest.raises(schedule.HolidayError, match="after today"):
        schedule.resolve_holiday_end(value, TODAY)


def test_an_end_beyond_sixty_days_is_refused(schedule):
    with pytest.raises(schedule.HolidayError, match="at most 60 days"):
        schedule.resolve_holiday_end(dt.date(2027, 2, 9), TODAY)  # today + 61
    with pytest.raises(schedule.HolidayError, match="at most 60 days"):
        schedule.resolve_holiday_end("2027-12-24", TODAY)


@pytest.mark.parametrize("value", ["", "tomorrow", "24.12.2026", "2026-13-01", "2026-12-32", None, 20261224, True, 1.5])
def test_something_that_is_not_a_date_is_refused(schedule, value):
    with pytest.raises(schedule.HolidayError, match="not a date"):
        schedule.resolve_holiday_end(value, TODAY)


# ------------------------------------------------------------------ the client


def test_the_holiday_is_posted_with_the_end_date_the_app_sends():
    cloud = holiday_cloud()
    client = build_with(cloud)

    client.set_holiday(SERIAL, dt.date(2026, 12, 24))

    [request] = cloud.requests
    assert (request.method, request.path, request.json) == ("POST", "/holiday", {"end_date": "2026-12-24"})
    assert client.request_counts()["command"] == 1


def build_with(cloud):
    from test_api_refresh import client_with

    return client_with(load_full("api"), cloud)


def test_the_holiday_mode_uses_the_configured_number_of_days():
    cloud = holiday_cloud()
    client = build_with(cloud)
    client.today = lambda: TODAY
    client.holiday_days = 7

    client.set_mode(SERIAL, "holiday")

    assert cloud.requests[0].json == {"end_date": "2026-12-17"}


def test_the_holiday_mode_defaults_to_fourteen_days():
    cloud = holiday_cloud()
    client = build_with(cloud)
    client.today = lambda: TODAY

    client.set_mode(SERIAL, "holiday")

    assert cloud.requests[0].json == {"end_date": "2026-12-24"}


@pytest.mark.parametrize(
    ("saved", "expected"),
    [({}, 14), ({"holiday_days": 7}, 7), ({"holiday_days": 0}, 1), ({"holiday_days": 99}, 60),
     ({"holiday_days": "x"}, 14), ({"holiday_days": None}, 14), ({"holiday_days": 7.0}, 7)],
)
def test_the_coordinator_hands_the_saved_length_to_the_client(integration, saved, expected):
    coordinator, client = build(integration, Cloud(), options=saved)

    assert client.holiday_days == expected
    assert coordinator.default_holiday_end() == TODAY + dt.timedelta(days=expected)


# ------------------------------------------------------------------ the service on the entity


def test_the_service_sends_the_holiday_and_remembers_the_end(integration, ha):
    entity, cloud = heater(integration, holiday_cloud())

    run(entity.async_set_holiday("2026-12-24"))

    assert [(r.path, r.json) for r in cloud.requests] == [("/holiday", {"end_date": "2026-12-24"})]
    assert entity.coordinator.holiday_until[SERIAL] == dt.date(2026, 12, 24)
    assert entity.status["Cmd"] == "65"  # shown as holiday at once
    assert ha.timers and ha.timers[0]["delay"] == 20  # and confirmed by the usual poll


def test_the_service_refuses_a_past_end_without_a_request(integration, ha):
    entity, cloud = heater(integration, holiday_cloud())

    for bad in ("2026-12-09", "2026-12-10", "2027-03-01", "soon"):
        with pytest.raises(Exception) as raised:
            run(entity.async_set_holiday(bad))
        assert type(raised.value).__name__ == "_ServiceValidationError"

    assert cloud.requests == []
    assert SERIAL not in entity.coordinator.holiday_until


@pytest.mark.parametrize("sent", [390, 395, 400, 430])
def test_the_service_is_refused_at_the_soft_and_the_hard_lock(integration, ha, sent):
    entity, cloud = heater(integration, holiday_cloud())
    fill(entity.coordinator.client, sent)

    with pytest.raises(Exception) as raised:
        run(entity.async_set_holiday("2026-12-24"))

    assert type(raised.value).__name__ == "_HomeAssistantError"
    assert cloud.requests == []
    assert SERIAL not in entity.coordinator.holiday_until


def test_the_service_goes_out_just_below_the_soft_lock(integration, ha):
    entity, cloud = heater(integration, holiday_cloud())
    fill(entity.coordinator.client, 389)

    run(entity.async_set_holiday("2026-12-24"))

    assert len(cloud.requests) == 1


def test_the_service_is_refused_while_the_account_is_rate_limited(integration, ha):
    entity, cloud = heater(integration, holiday_cloud())
    entity.coordinator.rate_limited = True

    with pytest.raises(Exception):
        run(entity.async_set_holiday("2026-12-24"))

    assert cloud.requests == []


def test_a_failed_request_remembers_nothing(integration, ha):
    from test_api_refresh import Reply

    entity, cloud = heater(integration, Cloud({("POST", "/holiday"): [Reply(500)]}))

    with pytest.raises(Exception):
        run(entity.async_set_holiday("2026-12-24"))

    assert SERIAL not in entity.coordinator.holiday_until
    assert entity.status["Cmd"] == "17"


# ------------------------------------------------------------------ the mode picker and leaving holiday


def test_the_mode_picker_sets_the_default_holiday_and_remembers_its_end(integration, ha):
    entity, cloud = heater(integration, holiday_cloud(), options={"holiday_days": 10})

    run(entity.async_set_operation_mode("holiday"))

    assert cloud.requests[0].json == {"end_date": "2026-12-20"}
    assert entity.coordinator.holiday_until[SERIAL] == dt.date(2026, 12, 20)


def test_auto_leaves_the_holiday_and_forgets_the_end(integration, ha):
    entity, cloud = heater(integration, holiday_cloud())
    run(entity.async_set_holiday("2026-12-24"))

    run(entity.async_set_operation_mode("auto"))

    assert cloud.paths[-1] == "POST /auto"
    assert SERIAL not in entity.coordinator.holiday_until
    assert entity.status["Cmd"] == "17"


def test_another_mode_also_forgets_the_end(integration, ha):
    entity, cloud = heater(integration, holiday_cloud())
    run(entity.async_set_holiday("2026-12-24"))

    run(entity.async_set_operation_mode("eco"))

    assert SERIAL not in entity.coordinator.holiday_until


def test_a_refused_mode_change_keeps_the_end(integration, ha):
    entity, cloud = heater(integration, holiday_cloud())
    run(entity.async_set_holiday("2026-12-24"))
    fill(entity.coordinator.client, 395)  # soft lock: eco is refused

    with pytest.raises(Exception):
        run(entity.async_set_operation_mode("eco"))

    assert entity.coordinator.holiday_until[SERIAL] == dt.date(2026, 12, 24)


# ------------------------------------------------------------------ what Home Assistant shows


def test_the_end_is_an_attribute_while_the_heater_is_on_holiday(integration, ha):
    entity, cloud = heater(integration, holiday_cloud(), status={"T_Avg": "50", "Cmd": "65"})
    entity.coordinator.holiday_until[SERIAL] = dt.date(2026, 12, 24)

    assert entity.extra_state_attributes["holiday_until"] == "2026-12-24"


def test_the_end_is_not_shown_in_another_mode(integration, ha):
    entity, cloud = heater(integration, holiday_cloud(), status={"T_Avg": "50", "Cmd": "17"})
    entity.coordinator.holiday_until[SERIAL] = dt.date(2026, 12, 24)

    assert "holiday_until" not in entity.extra_state_attributes


def test_the_end_is_not_shown_after_it_has_passed(integration, ha):
    entity, cloud = heater(integration, holiday_cloud(), status={"T_Avg": "50", "Cmd": "65"})
    entity.coordinator.holiday_until[SERIAL] = dt.date(2026, 12, 9)

    assert "holiday_until" not in entity.extra_state_attributes


def test_an_unknown_end_shows_no_attribute(integration, ha):
    entity, cloud = heater(integration, holiday_cloud(), status={"T_Avg": "50", "Cmd": "65"})

    assert "holiday_until" not in entity.extra_state_attributes  # set in the app, or before a restart


# ------------------------------------------------------------------ registration and options


def test_the_service_is_registered_on_the_water_heater_platform(integration, ha):
    water_heater = load_full("water_heater")
    coordinator, client = build(integration, Cloud())
    hass = SimpleNamespace(data={"thermowatt_smart": {"E1": coordinator}})
    added = []

    run(water_heater.async_setup_entry(hass, SimpleNamespace(entry_id="E1"), added.extend))

    registered = {name: (schema, func) for name, schema, func in ha.services}
    assert {name: func for name, (schema, func) in registered.items()} == {
        "set_holiday": "async_set_holiday", "set_schedule": "async_set_schedule",
    }
    schema, func = registered["set_holiday"]
    import voluptuous as vol

    checked = vol.Schema(schema)
    assert checked({"end": "2026-12-24"}) == {"end": "2026-12-24"}
    assert checked({"end": dt.date(2026, 12, 24)})["end"] == dt.date(2026, 12, 24)
    with pytest.raises(vol.Invalid):
        checked({})
    assert hasattr(water_heater.ThermowattWaterHeater, func)


class _Hass:
    class config_entries:
        @staticmethod
        def async_get_entry(entry_id):
            return SimpleNamespace(options={"holiday_days": 21})


def options_flow(config_flow):
    flow = config_flow.ThermowattOptionsFlow()
    flow.hass = _Hass()
    flow.handler = "E1"
    return flow


def good(**changes):
    return {"element_kw": 3.6, "poll_interval": 600, "quota_warn": 200, "quota_soft": 230,
            "quota_hard": 400, **changes}


def test_the_options_offer_the_holiday_length_with_its_saved_value(config_flow):
    form = run(options_flow(config_flow).async_step_init(None))

    assert form["data_schema"](good())["holiday_days"] == 21


def test_the_holiday_length_is_limited_to_one_to_sixty_days(config_flow):
    import voluptuous as vol

    form = run(options_flow(config_flow).async_step_init(None))
    for ok_days in (1, 60):
        assert form["data_schema"](good(holiday_days=ok_days))["holiday_days"] == ok_days
    for bad in (0, 61, -3):
        with pytest.raises(vol.Invalid):
            form["data_schema"](good(holiday_days=bad))
