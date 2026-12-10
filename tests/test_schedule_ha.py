"""The plan in Home Assistant: windows, the set_schedule service, the schedule sensor, the read timer."""
from __future__ import annotations

import asyncio
import json
import pathlib
import re

import pytest
import voluptuous as vol

from conftest import PKG_DIR, load_full
from helpers_schedule import (
    DAY, REAL_PLAN, SERIAL, Cloud, build, day, fill, heater, ok, plan_with,
)
from test_api_refresh import Reply


def run(coroutine):
    return asyncio.run(coroutine)


# ------------------------------------------------------------------ parsing windows


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("06:00-10:00", [(6, 10)]),
        ("06:00-10:00, 18:00-24:00", [(6, 10), (18, 24)]),
        ("18:00-24:00;06:00-10:00", [(6, 10), (18, 24)]),  # sorted
        (" 6:00 - 10:00 ", [(6, 10)]),
        ("00:00-24:00", [(0, 24)]),
        ("06:00-08:00, 08:00-10:00", [(6, 8), (8, 10)]),  # touching is fine
        (["06:00-10:00", "18:00-24:00"], [(6, 10), (18, 24)]),
        (["06:00-10:00, 18:00-24:00"], [(6, 10), (18, 24)]),
        ("none", []),
        ("OFF", []),
        ("", []),
        ([], []),
        (["none"], []),
    ],
)
def test_windows_are_read_in_the_forms_the_service_accepts(schedule, text, expected):
    assert schedule.parse_windows(text) == expected


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("06:30-10:00", "whole hours"),  # the heater has no half hours
        ("06:00-10:30", "whole hours"),
        ("10:00-06:00", "end after it starts"),
        ("22:00-02:00", "midnight"),
        ("06:00-06:00", "end after it starts"),
        ("06:00-09:00, 08:00-10:00", "overlap"),
        ("24:00-24:00", "00:00 to 24:00"),
        ("06:00-25:00", "00:00 to 24:00"),
        ("morning", "not a window"),
        ("06-10", "not a window"),
        ("06:00-10:00, none", "can't be combined"),
        ([6, 10], "not a window"),
        (7, "not a list of windows"),
        (None, "No windows"),
    ],
)
def test_a_window_that_cannot_be_planned_is_refused(schedule, text, message):
    with pytest.raises(schedule.SchedulePlanError, match=message):
        schedule.parse_windows(text)


# ------------------------------------------------------------------ windows to hours and back


def test_windows_become_the_hours_they_cover_with_no_off_by_one(schedule):
    hours = schedule.windows_to_hours([(6, 10), (18, 24)], 30, 60)

    assert "".join(f"{v:02d}" for v in hours) == DAY  # 06:00 to 10:00 is hours 6, 7, 8, 9
    assert hours[5] == 30 and hours[6] == 60 and hours[9] == 60 and hours[10] == 30
    assert hours[17] == 30 and hours[18] == 60 and hours[23] == 60


def test_a_window_to_midnight_and_one_from_midnight_cover_the_edges(schedule):
    hours = schedule.windows_to_hours([(0, 1), (23, 24)], 30, 60)

    assert hours[0] == 60 and hours[1] == 30 and hours[22] == 30 and hours[23] == 60
    assert len(hours) == 24


def test_the_real_plan_reads_back_as_its_windows(schedule):
    plan = schedule.parse_plan(REAL_PLAN)

    assert schedule.hours_to_windows(plan.days[0], 30) == [(6, 10, 60), (18, 24, 60)]
    described = schedule.describe_plan(plan)
    assert described["monday"] == described["sunday"] == "06:00-10:00, 18:00-24:00"
    assert (described["base_temperature"], described["comfort_temperature"], described["time_prg"]) == (30, 60, "0")
    assert described["hourly"]["thursday"][6] == 60 and len(described["hourly"]["thursday"]) == 24


def test_a_lower_level_is_marked_and_a_flat_day_is_none(schedule):
    plan = schedule.parse_plan(plan_with(
        DayPrg_0=day({6: 50, 7: 50, 8: 60, 20: 60}), DayPrg_1="30" * 24,
    ))
    described = schedule.describe_plan(plan)

    assert described["monday"] == "06:00-08:00 @50, 08:00-09:00, 20:00-21:00"
    assert described["tuesday"] == "none"


def test_windows_survive_a_round_trip_through_the_plan(schedule):
    plan = schedule.parse_plan(REAL_PLAN)
    for index in range(7):
        windows = [(a, b) for a, b, _ in schedule.hours_to_windows(plan.days[index], 30)]
        assert schedule.windows_to_hours(windows, 30, 60) == plan.days[index]


# ------------------------------------------------------------------ building the changed plan


def real(schedule):
    return schedule.parse_plan(REAL_PLAN)


def test_only_the_given_days_change(schedule):
    new = schedule.apply_changes(real(schedule), {2: [(7, 9)]})

    assert new.day_string(2) == day({7: 60, 8: 60})
    assert [new.day_string(i) for i in (0, 1, 3, 4, 5, 6)] == [DAY] * 6


def test_an_empty_window_list_clears_the_day_to_the_hold_temperature(schedule):
    new = schedule.apply_changes(real(schedule), {4: []})

    assert new.day_string(4) == "30" * 24


def test_the_window_temperature_defaults_to_the_plans_highest_level(schedule):
    plan = schedule.parse_plan(plan_with(DayPrg_3=day({1: 65})))

    assert schedule.apply_changes(plan, {0: [(5, 6)]}).days[0][5] == 65
    assert schedule.apply_changes(plan, {0: [(5, 6)]}, 55).days[0][5] == 55


def test_a_flat_plan_needs_a_window_temperature(schedule):
    flat = schedule.parse_plan({"Time_prg": "0", **{f"DayPrg_{i}": "30" * 24 for i in range(7)}})

    with pytest.raises(schedule.SchedulePlanError, match="give window_temperature"):
        schedule.apply_changes(flat, {0: [(5, 6)]})
    assert schedule.apply_changes(flat, {0: [(5, 6)]}, 60).days[0][5] == 60


@pytest.mark.parametrize("temperature", [30, 25])
def test_a_window_must_be_above_the_hold_temperature(schedule, temperature):
    with pytest.raises(schedule.SchedulePlanError, match="must be above the hold temperature"):
        schedule.apply_changes(real(schedule), {0: [(5, 6)]}, temperature)


@pytest.mark.parametrize("name", ["window_temperature", "tcomfort"])
@pytest.mark.parametrize("value", [19, 71, 100, -1, True, 55.5])
def test_temperatures_outside_the_heaters_range_are_refused(schedule, name, value):
    kwargs = {name: value}
    with pytest.raises(schedule.SchedulePlanError, match="whole number from 20 to 70"):
        schedule.apply_changes(real(schedule), {0: [(5, 6)]}, **kwargs)


def test_tcomfort_moves_every_hour_that_held_the_old_value(schedule):
    new = schedule.apply_changes(real(schedule), {}, tcomfort=45)

    assert all(new.day_string(i) == "45" * 6 + "60" * 4 + "45" * 8 + "60" * 6 for i in range(7))
    assert new.base_temperature == 45 and new.comfort_temperature == 60


def test_tcomfort_with_windows_uses_the_new_hold_temperature_for_the_edited_day(schedule):
    new = schedule.apply_changes(real(schedule), {1: [(8, 9)]}, tcomfort=45)

    assert new.days[1][8] == 60 and new.days[1][0] == 45 and new.days[1][9] == 45
    assert new.days[0][0] == 45 and new.days[0][6] == 60  # untouched day, moved hold


def test_tcomfort_leaves_other_levels_alone(schedule):
    plan = schedule.parse_plan(plan_with(DayPrg_0=day({3: 50, 6: 60})))

    new = schedule.apply_changes(plan, {}, tcomfort=40)

    assert new.days[0][3] == 50 and new.days[0][0] == 40


def test_an_unknown_weekday_is_refused(schedule):
    with pytest.raises(schedule.SchedulePlanError, match="not a weekday"):
        schedule.apply_changes(real(schedule), {7: [(1, 2)]})


# ------------------------------------------------------------------ the service on the entity


def write_cloud(read=REAL_PLAN):
    return Cloud({
        ("GET", "/auto/raw-temperatures"): [ok(read)],
        ("POST", "/auto/raw-temperatures"): [ok()],
        ("POST", "/tcomfort"): [ok()],
    })


def validation_error(raised) -> bool:
    return type(raised.value).__name__ == "_ServiceValidationError"


def test_the_service_turns_windows_into_the_posted_plan(integration, ha):
    entity, cloud = heater(integration, write_cloud())

    run(entity.async_set_schedule(monday="07:00-09:00, 20:00-22:00", saturday="none"))

    posted = cloud.requests[-1].json
    assert posted["DayPrg_0"] == day({7: 60, 8: 60, 20: 60, 21: 60})
    assert posted["DayPrg_5"] == "30" * 24
    assert [posted[f"DayPrg_{i}"] for i in (1, 2, 3, 4, 6)] == [DAY] * 5
    assert posted["Time_prg"] == "5208"
    assert cloud.paths == ["GET /auto/raw-temperatures", "POST /auto/raw-temperatures"]
    assert all(len(posted[f"DayPrg_{i}"]) == 48 for i in range(7))


def test_the_service_takes_a_window_temperature_and_tcomfort_together(integration, ha):
    entity, cloud = heater(integration, write_cloud())

    run(entity.async_set_schedule(tuesday=["06:00-08:00"], window_temperature=55, tcomfort=40))

    assert cloud.paths == ["GET /auto/raw-temperatures", "POST /tcomfort", "POST /auto/raw-temperatures"]
    assert cloud.requests[1].json == {"tcomfort": 40}
    posted = cloud.requests[2].json
    assert posted["DayPrg_1"] == day({6: 55, 7: 55}, base=40)
    assert posted["DayPrg_0"] == "40" * 6 + "60" * 4 + "40" * 8 + "60" * 6  # other days: hold moved only
    assert posted["Time_prg"] == "5208"


def test_tcomfort_alone_is_saved_with_time_prg_zero_like_the_app(integration, ha):
    entity, cloud = heater(integration, write_cloud())

    run(entity.async_set_schedule(tcomfort=45))

    assert cloud.paths == ["GET /auto/raw-temperatures", "POST /tcomfort", "POST /auto/raw-temperatures"]
    assert cloud.requests[2].json["Time_prg"] == "0"
    assert cloud.requests[2].json["DayPrg_3"] == "45" * 6 + "60" * 4 + "45" * 8 + "60" * 6


def test_the_service_is_confirmed_by_a_read_after_the_usual_delay(integration, ha):
    cloud = write_cloud()
    entity, cloud = heater(integration, cloud)

    run(entity.async_set_schedule(monday="07:00-09:00"))

    assert [t["delay"] for t in ha.timers] == [20]
    assert entity.coordinator.schedules[SERIAL].plan.days[0][7] == 60


@pytest.mark.parametrize(
    "fields",
    [
        {"monday": "06:30-10:00"},
        {"monday": "10:00-06:00"},
        {"monday": "06:00-09:00, 08:00-10:00"},
        {"monday": "soon"},
        {"monday": "06:00-10:00", "window_temperature": 99},
        {"monday": "06:00-10:00", "window_temperature": 10},
        {"tcomfort": 99},
        {},
        {"window_temperature": 60},  # no day, no tcomfort: nothing to do
    ],
)
def test_a_bad_request_is_refused_before_the_first_request(integration, ha, fields):
    entity, cloud = heater(integration, write_cloud())

    with pytest.raises(Exception) as raised:
        run(entity.async_set_schedule(**fields))

    assert validation_error(raised)
    assert cloud.requests == []


def test_a_window_not_above_the_hold_temperature_is_refused_after_the_read_but_before_the_write(integration, ha):
    entity, cloud = heater(integration, write_cloud())

    with pytest.raises(Exception) as raised:
        run(entity.async_set_schedule(monday="06:00-10:00", window_temperature=30))

    assert validation_error(raised)
    assert cloud.paths == ["GET /auto/raw-temperatures"]


def test_a_service_call_that_changes_nothing_writes_nothing(integration, ha):
    entity, cloud = heater(integration, write_cloud())

    run(entity.async_set_schedule(monday="06:00-10:00, 18:00-24:00"))  # what Monday already is

    assert cloud.paths == ["GET /auto/raw-temperatures"]


@pytest.mark.parametrize("sent", [389, 390, 400, 430])
def test_the_service_is_refused_at_the_soft_lock_and_where_it_could_not_finish(integration, ha, sent):
    entity, cloud = heater(integration, write_cloud())
    fill(entity.coordinator.client, sent)

    with pytest.raises(Exception) as raised:
        run(entity.async_set_schedule(monday="07:00-09:00"))

    assert type(raised.value).__name__ == "_HomeAssistantError"
    assert cloud.requests == []


def test_the_service_never_writes_over_an_empty_plan(integration, ha):
    empty = {"Time_prg": "0", **{f"DayPrg_{i}": "" for i in range(7)}}
    entity, cloud = heater(integration, write_cloud(read=empty))

    with pytest.raises(Exception) as raised:
        run(entity.async_set_schedule(monday="07:00-09:00"))

    assert "Nothing was written" in str(raised.value)
    assert cloud.paths == ["GET /auto/raw-temperatures"]


def test_the_service_never_writes_over_a_plan_with_a_short_day(integration, ha):
    entity, cloud = heater(integration, write_cloud(read=plan_with(DayPrg_6=DAY[:-2])))

    with pytest.raises(Exception):
        run(entity.async_set_schedule(monday="07:00-09:00"))

    assert cloud.paths == ["GET /auto/raw-temperatures"]


def test_the_limits_come_from_the_heaters_status(integration, ha):
    entity, cloud = heater(integration, write_cloud(), status={"T_Avg": "50", "T_set_min": "20", "T_set_max": "65"})

    with pytest.raises(Exception) as raised:
        run(entity.async_set_schedule(monday="07:00-09:00", window_temperature=66))

    assert validation_error(raised) and cloud.requests == []


def test_the_service_schema_takes_text_or_a_list_for_each_day(integration, ha):
    water_heater = load_full("water_heater")
    schema = vol.Schema(water_heater.SET_SCHEDULE_SCHEMA)

    assert schema({"monday": "06:00-10:00"}) == {"monday": "06:00-10:00"}
    assert schema({"friday": ["06:00-10:00", "18:00-24:00"], "window_temperature": "55"})["window_temperature"] == 55
    assert schema({"tcomfort": 40}) == {"tcomfort": 40}
    for bad in ({"monday": 5}, {"window_temperature": 100}, {"tcomfort": -1}, {"funday": "x"}):
        with pytest.raises(vol.Invalid):
            schema(bad)


# ------------------------------------------------------------------ services.yaml and translations agree with the code


def yaml_services() -> dict[str, list[str]]:
    """Top-level service names and their field names, from services.yaml (no YAML library needed)."""
    services: dict[str, list[str]] = {}
    current = None
    in_fields = False
    for line in (PKG_DIR / "services.yaml").read_text().splitlines():
        if match := re.fullmatch(r"([a-z_]+):", line):
            current, in_fields = match.group(1), False
            services[current] = []
        elif line == "  fields:":
            in_fields = True
        elif in_fields and (match := re.fullmatch(r"    ([a-z_]+):", line)):
            services[current].append(match.group(1))
    return services


def test_services_yaml_translations_and_schemas_list_the_same_services_and_fields(integration, ha):
    water_heater = load_full("water_heater")
    schemas = {
        "set_holiday": water_heater.SET_HOLIDAY_SCHEMA,
        "set_schedule": water_heater.SET_SCHEDULE_SCHEMA,
    }
    translated = json.loads((PKG_DIR / "translations" / "en.json").read_text())["services"]
    from_yaml = yaml_services()

    assert set(from_yaml) == set(translated) == set(schemas)
    for name, schema in schemas.items():
        fields = sorted(str(key) for key in schema)
        assert sorted(from_yaml[name]) == fields
        assert sorted(translated[name]["fields"]) == fields


# ------------------------------------------------------------------ the sensor


def sensor_for(integration, sensor, plan=None, *, stale=False, error=None):
    entity_cloud = Cloud()
    coordinator, client = build(integration, entity_cloud)
    state = coordinator.schedules[SERIAL]
    if plan is not None:
        state.plan = load_full("schedule").parse_plan(plan)
        state.read_at = 1_765_000_000.0
    state.stale, state.error = stale, error
    return sensor.ThermowattScheduleSensor(coordinator, SERIAL), coordinator


def test_the_sensor_is_unavailable_until_a_plan_has_been_read(integration, sensor, ha):
    entity, coordinator = sensor_for(integration, sensor)

    assert entity.available is False and entity.native_value is None and entity.extra_state_attributes == {}


def test_the_sensor_shows_todays_windows_and_the_week(integration, sensor, ha, monkeypatch):
    import datetime as dt

    from helpers_schedule import NICOSIA

    util = __import__("sys").modules["homeassistant.util.dt"]
    entity, coordinator = sensor_for(integration, sensor, plan_with(DayPrg_3=day({12: 55})))
    monkeypatch.setattr(util, "now", lambda: dt.datetime(2026, 12, 10, 14, 48, tzinfo=NICOSIA))  # a Thursday

    assert entity.available is True
    assert entity.native_value == "12:00-13:00 @55"
    attrs = entity.extra_state_attributes
    assert attrs["thursday"] == entity.native_value
    assert attrs["monday"] == "06:00-10:00, 18:00-24:00"
    assert (attrs["base_temperature"], attrs["stale"], attrs["confirmed"]) == (30, False, True)
    assert attrs["read_at"].startswith("2025-12-")  # ISO timestamp of the read
    assert len(attrs["hourly"]["monday"]) == 24 and "error" not in attrs


def test_a_stale_plan_stays_visible_and_says_why(integration, sensor, ha):
    entity, coordinator = sensor_for(integration, sensor, REAL_PLAN, stale=True, error="The heater returned an empty schedule")

    attrs = entity.extra_state_attributes
    assert entity.available is True
    assert attrs["stale"] is True and "empty schedule" in attrs["error"]
    assert attrs["monday"] == "06:00-10:00, 18:00-24:00"


def test_a_write_the_heater_does_not_show_is_flagged(integration, sensor, ha):
    entity, coordinator = sensor_for(integration, sensor, REAL_PLAN)
    coordinator.schedules[SERIAL].mismatch = True

    assert entity.extra_state_attributes["confirmed"] is False


def test_the_sensor_is_added_for_every_heater(integration, sensor, ha):
    from types import SimpleNamespace

    coordinator, client = build(integration, Cloud())
    hass = SimpleNamespace(data={"thermowatt_smart": {"E1": coordinator}})
    entry = SimpleNamespace(entry_id="E1", options={})
    added = []

    run(sensor.async_setup_entry(hass, entry, added.extend))

    assert [type(e).__name__ for e in added].count("ThermowattScheduleSensor") == 1


# ------------------------------------------------------------------ the read timer


def test_the_plan_is_read_at_start_and_again_after_six_hours(integration, ha):
    cloud = Cloud({("GET", "/auto/raw-temperatures"): [ok(REAL_PLAN)]})
    coordinator, client = build(integration, cloud)

    run(coordinator.async_start_schedule_reads())

    assert cloud.paths == ["GET /auto/raw-temperatures"]
    assert coordinator.schedules[SERIAL].plan is not None
    [timer] = ha.timers
    assert timer["delay"] == 6 * 3600
    run(timer["action"](None))
    assert len(cloud.requests) == 2 and ha.timers[1]["delay"] == 6 * 3600


def test_a_plan_that_could_not_be_read_is_retried_after_half_an_hour(integration, ha):
    cloud = Cloud({("GET", "/auto/raw-temperatures"): [Reply(500)]})
    coordinator, client = build(integration, cloud)

    run(coordinator.async_start_schedule_reads())

    assert ha.timers[0]["delay"] == 1800
    assert coordinator.schedules[SERIAL].stale is True


def test_at_the_soft_lock_the_timer_asks_nothing_and_comes_back(integration, ha):
    cloud = Cloud({("GET", "/auto/raw-temperatures"): [ok(REAL_PLAN)]})
    coordinator, client = build(integration, cloud)
    fill(client, 395)

    run(coordinator.async_start_schedule_reads())

    assert cloud.requests == [] and ha.timers[0]["delay"] == 1800


def test_an_offline_heater_is_not_asked(integration, ha):
    cloud = Cloud({("GET", "/auto/raw-temperatures"): [ok(REAL_PLAN)]})
    coordinator, client = build(integration, cloud)
    coordinator.offline = {SERIAL}

    run(coordinator.async_start_schedule_reads())

    assert cloud.requests == []


def test_shutdown_cancels_the_read_timer_and_a_pending_confirm(integration, ha):
    cloud = write_cloud()
    coordinator, client = build(integration, cloud)
    run(coordinator.async_start_schedule_reads())
    run(coordinator.async_write_plan(SERIAL, lambda plan: load_full("schedule").apply_changes(plan, {0: [(7, 8)]})))

    run(coordinator.async_shutdown())

    assert all(timer["cancelled"] for timer in ha.timers) and len(ha.timers) == 2


def test_a_status_poll_never_reads_the_plan(integration, ha):
    # The plan has its own timer: a poll asks /status and nothing else.
    cloud = Cloud({("GET", "/status"): [ok({"T_Avg": "50", "Cmd": "17"})]})
    coordinator, client = build(integration, cloud)

    run(coordinator.async_refresh())

    assert cloud.paths == ["GET /status"]
