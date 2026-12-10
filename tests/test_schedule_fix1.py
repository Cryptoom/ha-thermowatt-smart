"""Fix round 1 of the weekly schedule: hold above the windows, half written plans, parallel writes,
read backoff, the weekday mapping, payload checks and the small corrections."""
from __future__ import annotations

import asyncio
import datetime as dt
import sys

import pytest
import voluptuous as vol

from conftest import PKG_DIR, load_full
from helpers_schedule import (
    DAY, NICOSIA, REAL_PLAN, SERIAL, Cloud, build, day, heater, ok, plan_with,
)
from test_api_refresh import Reply
from test_schedule_ha import sensor_for, validation_error, write_cloud


def run(coroutine):
    return asyncio.run(coroutine)


def real(schedule):
    return schedule.parse_plan(REAL_PLAN)


def test_the_fixture_is_the_real_backup_string():
    assert DAY == "303030303030606060603030303030303030606060606060"
    assert all(REAL_PLAN[f"DayPrg_{i}"] == DAY for i in range(7)) and len(DAY) == 48


# ------------------------------------------------------------------ 1. hold above the windows


@pytest.mark.parametrize("tcomfort", [60, 61, 65, 70])
def test_a_hold_at_or_above_the_windows_is_refused_on_the_real_plan(schedule, tcomfort):
    with pytest.raises(schedule.SchedulePlanError, match="must stay below the plan's heating level"):
        schedule.apply_changes(real(schedule), {}, tcomfort=tcomfort)


def test_a_hold_just_below_the_windows_is_fine(schedule):
    new = schedule.apply_changes(real(schedule), {}, tcomfort=59)

    assert new.base_temperature == 59 and new.comfort_temperature == 60


def test_a_higher_window_temperature_in_the_same_call_lifts_the_windows_with_the_hold(schedule):
    new = schedule.apply_changes(real(schedule), {}, window_temperature=70, tcomfort=65)

    assert new.day_string(0) == "65" * 6 + "70" * 4 + "65" * 8 + "70" * 6
    assert new.base_temperature == 65 and new.comfort_temperature == 70
    described = schedule.describe_plan(new)
    assert described["monday"] == "06:00-10:00, 18:00-24:00" and described["base_temperature"] == 65
    assert schedule.in_comfort_window(new, dt.datetime(2026, 12, 7, 7, 0)) is True
    assert schedule.in_comfort_window(new, dt.datetime(2026, 12, 7, 12, 0)) is False


def test_a_window_temperature_not_above_the_new_hold_does_not_rescue_it(schedule):
    with pytest.raises(schedule.SchedulePlanError, match="must stay below"):
        schedule.apply_changes(real(schedule), {}, window_temperature=65, tcomfort=65)


def test_a_lower_level_that_the_new_hold_would_swallow_is_refused_too(schedule):
    plan = schedule.parse_plan(plan_with(DayPrg_0=day({3: 50, 6: 60})))

    with pytest.raises(schedule.SchedulePlanError, match="must stay below"):
        schedule.apply_changes(plan, {}, tcomfort=55)  # the 50 C hour would sit under the hold


def test_the_service_refuses_a_hold_above_the_windows_before_any_write(integration, ha):
    entity, cloud = heater(integration, write_cloud())

    with pytest.raises(Exception) as raised:
        run(entity.async_set_schedule(tcomfort=65))

    assert validation_error(raised)
    assert cloud.paths == ["GET /auto/raw-temperatures"]


def test_the_service_writes_a_lifted_plan_when_the_window_temperature_comes_along(integration, ha):
    entity, cloud = heater(integration, write_cloud())

    run(entity.async_set_schedule(tcomfort=65, window_temperature=70))

    assert cloud.paths == ["GET /auto/raw-temperatures", "POST /tcomfort", "POST /auto/raw-temperatures"]
    assert cloud.requests[2].json["DayPrg_0"] == "65" * 6 + "70" * 4 + "65" * 8 + "70" * 6


# ------------------------------------------------------------------ 2. half written, validate first


def partial_cloud():
    return Cloud({
        ("GET", "/auto/raw-temperatures"): [ok(REAL_PLAN), ok(plan_with(**{f"DayPrg_{i}": "45" * 6 + "60" * 4 + "45" * 8 + "60" * 6 for i in range(7)}))],
        ("POST", "/tcomfort"): [ok()],
        ("POST", "/auto/raw-temperatures"): [Reply(500)],
    })


def test_a_failed_plan_write_after_tcomfort_marks_the_plan_stale_and_reads_again_soon(integration, ha):
    entity, cloud = heater(integration, partial_cloud())
    coordinator = entity.coordinator
    state = coordinator.schedules[SERIAL]

    with pytest.raises(Exception) as raised:
        run(entity.async_set_schedule(tcomfort=45))

    assert "hold temperature was changed to 45" in str(raised.value)
    assert state.stale is True and "hold temperature was changed" in state.error
    assert state.plan.base_temperature == 30  # the old plan stays visible, flagged stale
    assert [timer["delay"] for timer in ha.timers] == [180]
    # The recheck reads what the heater really has and clears the flag.
    run(ha.timers[0]["action"](None))
    assert state.stale is False and state.plan.base_temperature == 45


def test_a_failed_plan_write_without_a_hold_change_is_not_flagged(integration, ha):
    cloud = Cloud({("GET", "/auto/raw-temperatures"): [ok(REAL_PLAN)], ("POST", "/auto/raw-temperatures"): [Reply(500)]})
    entity, cloud = heater(integration, cloud)

    with pytest.raises(Exception):
        run(entity.async_set_schedule(monday="07:00-09:00"))

    assert entity.coordinator.schedules[SERIAL].stale is False and ha.timers == []


def test_an_invalid_plan_is_refused_before_tcomfort_goes_out(integration, ha):
    schedule = load_full("schedule")
    cloud = write_cloud()
    coordinator, client = build(integration, cloud)

    def broken(plan):  # a day of 23 hours: 46 digits
        return schedule.Plan((plan.days[0][:-1],) + plan.days[1:], plan.time_prg)

    with pytest.raises(Exception) as raised:
        run(coordinator.async_write_plan(SERIAL, broken, tcomfort=45))

    assert "Nothing was written" in str(raised.value)
    assert cloud.paths == ["GET /auto/raw-temperatures"]  # no POST /tcomfort
    assert coordinator.schedules[SERIAL].stale is False


# ------------------------------------------------------------------ 3. parallel writes


class _YieldingHass:
    """Gives other tasks a turn before each request, as a real executor does."""

    loop = None

    def __init__(self, inner):
        self.config_entries = inner.config_entries

    async def async_add_executor_job(self, func, *args):
        await asyncio.sleep(0)
        return func(*args)


class _ServerPlan(Cloud):
    """A cloud that keeps the plan: GET returns the last POSTed plan."""

    def __init__(self):
        super().__init__({("POST", "/auto/raw-temperatures"): [ok()]})
        self.plan = dict(REAL_PLAN)

    def request(self, method, url, headers=None, json=None, data=None, **kwargs):
        path = url.split("/api/v1", 1)[1]
        if (method, path) == ("GET", "/auto/raw-temperatures"):
            self.requests.append(type("R", (), {"method": method, "path": path, "json": None, "headers": {}}))
            return ok(dict(self.plan))
        if (method, path) == ("POST", "/auto/raw-temperatures"):
            self.plan = dict(json)
        return super().request(method, url, headers, json, data, **kwargs)


def test_two_changes_to_different_days_at_once_both_survive(integration, ha):
    schedule = load_full("schedule")
    cloud = _ServerPlan()
    coordinator, client = build(integration, cloud)
    coordinator.hass = _YieldingHass(coordinator.hass)

    async def both():
        await asyncio.gather(
            coordinator.async_write_plan(SERIAL, lambda plan: schedule.apply_changes(plan, {0: [(7, 8)]})),
            coordinator.async_write_plan(SERIAL, lambda plan: schedule.apply_changes(plan, {1: [(9, 10)]})),
        )

    run(both())

    final = cloud.plan
    assert final["DayPrg_0"] == day({7: 60}) and final["DayPrg_1"] == day({9: 60})
    assert cloud.paths == [
        "GET /auto/raw-temperatures", "POST /auto/raw-temperatures",
        "GET /auto/raw-temperatures", "POST /auto/raw-temperatures",
    ]


def test_a_plan_read_waits_for_a_running_write(integration, ha):
    schedule = load_full("schedule")
    cloud = _ServerPlan()
    coordinator, client = build(integration, cloud)
    coordinator.hass = _YieldingHass(coordinator.hass)

    async def both():
        await asyncio.gather(
            coordinator.async_write_plan(SERIAL, lambda plan: schedule.apply_changes(plan, {0: [(7, 8)]})),
            coordinator.async_read_schedule(SERIAL),
        )

    run(both())

    assert cloud.paths == ["GET /auto/raw-temperatures", "POST /auto/raw-temperatures", "GET /auto/raw-temperatures"]


# ------------------------------------------------------------------ 4. backoff and the frost hour


def test_a_plan_the_heater_keeps_returning_invalid_is_asked_less_and_less_often(integration, ha):
    zeroed = {"Time_prg": "0", **{f"DayPrg_{i}": "00" * 24 for i in range(7)}}
    cloud = Cloud({("GET", "/auto/raw-temperatures"): [ok(zeroed)]})
    coordinator, client = build(integration, cloud)

    run(coordinator.async_start_schedule_reads())
    for _ in range(6):
        run(ha.timers[-1]["action"](None))

    assert [timer["delay"] for timer in ha.timers] == [1800, 3600, 7200, 14400, 21600, 21600, 21600]
    assert coordinator.schedules[SERIAL].parse_failures == 7


def test_a_failing_request_keeps_the_half_hour_retry(integration, ha):
    cloud = Cloud({("GET", "/auto/raw-temperatures"): [Reply(500)]})
    coordinator, client = build(integration, cloud)

    run(coordinator.async_start_schedule_reads())
    for _ in range(3):
        run(ha.timers[-1]["action"](None))

    assert [timer["delay"] for timer in ha.timers] == [1800] * 4  # a network fault is not a bad plan


def test_a_good_plan_ends_the_backoff(integration, ha):
    zeroed = {"Time_prg": "0", **{f"DayPrg_{i}": "00" * 24 for i in range(7)}}
    cloud = Cloud({("GET", "/auto/raw-temperatures"): [ok(zeroed), ok(zeroed), ok(REAL_PLAN)]})
    coordinator, client = build(integration, cloud)

    run(coordinator.async_start_schedule_reads())
    run(ha.timers[-1]["action"](None))
    run(ha.timers[-1]["action"](None))

    assert [timer["delay"] for timer in ha.timers] == [1800, 3600, 6 * 3600]
    assert coordinator.schedules[SERIAL].parse_failures == 0


def test_the_retry_delay_doubles_up_to_the_cap(schedule):
    assert [schedule.retry_delay(n, 1800, 21600) for n in (0, 1, 2, 3, 4, 5, 6, 99)] == [
        1800, 1800, 3600, 7200, 14400, 21600, 21600, 21600,
    ]


def test_a_plan_with_a_frost_hour_is_accepted_not_looped_on(schedule):
    plan = schedule.parse_plan(plan_with(DayPrg_2=day({3: 16})))  # the status range says 20 to 70

    # Read and shown, but the frost hour is not the hold temperature (round 2): the plan is not editable.
    assert plan.days[2][3] == 16 and plan.base_temperature == 30 and plan.has_frost_hours is True
    assert schedule.parse_plan(plan_with(DayPrg_2=day({3: 16})), 20, 70).days[2][3] == 16
    with pytest.raises(schedule.SchedulePlanError, match="outside 16-70"):
        schedule.parse_plan(plan_with(DayPrg_2=day({3: 15})), 20, 70)


# ------------------------------------------------------------------ 5. DayPrg_0 is Monday


def _flat_week_with(**days: str) -> dict:
    return plan_with(**{**{f"DayPrg_{i}": "30" * 24 for i in range(7)}, **days})


MONDAY_ONLY = _flat_week_with(DayPrg_0=day({8: 60}))
WEEK_2026 = [dt.datetime(2026, 12, 7 + i, 8, 30) for i in range(7)]  # Monday 7 Dec to Sunday 13 Dec


def test_a_window_only_in_dayprg_0_is_a_window_only_on_monday(schedule):
    plan = schedule.parse_plan(MONDAY_ONLY)

    assert [schedule.in_comfort_window(plan, when) for when in WEEK_2026] == [True] + [False] * 6
    assert schedule.in_comfort_window(plan, dt.datetime(2026, 12, 7, 9, 30)) is False  # the next hour
    assert schedule.in_comfort_window(plan, dt.datetime(2026, 12, 14, 8, 30)) is True  # next Monday


def test_a_window_only_in_dayprg_6_is_a_window_only_on_sunday(schedule):
    plan = schedule.parse_plan(_flat_week_with(DayPrg_6=day({8: 60})))

    assert [schedule.in_comfort_window(plan, when) for when in WEEK_2026] == [False] * 6 + [True]


def test_describe_plan_names_the_weekday_of_each_daily_string(schedule):
    described = schedule.describe_plan(schedule.parse_plan(MONDAY_ONLY))

    assert described["monday"] == "08:00-09:00"
    assert [described[name] for name in schedule.DAY_NAMES[1:]] == ["none"] * 6


def test_the_service_writes_a_monday_window_into_dayprg_0(integration, ha):
    entity, cloud = heater(integration, write_cloud())

    run(entity.async_set_schedule(monday="08:00-09:00", tuesday="none", wednesday="none", thursday="none",
                                  friday="none", saturday="none", sunday="none"))

    posted = cloud.requests[-1].json
    assert posted["DayPrg_0"] == day({8: 60}) and all(posted[f"DayPrg_{i}"] == "30" * 24 for i in range(1, 7))


def test_the_sensor_state_follows_the_weekday(integration, sensor, ha, monkeypatch):
    util = sys.modules["homeassistant.util.dt"]
    entity, coordinator = sensor_for(integration, sensor, MONDAY_ONLY)

    shown = []
    for when in WEEK_2026:
        monkeypatch.setattr(util, "now", lambda when=when: when.replace(tzinfo=NICOSIA))
        shown.append(entity.native_value)

    assert shown == ["08:00-09:00"] + ["none"] * 6


def test_the_adaptive_interval_follows_the_weekday(schedule):
    plan = schedule.parse_plan(MONDAY_ONLY)

    def seconds(when):
        return schedule.adaptive_seconds([plan], when, inside=180, outside=480, fallback=300)

    assert [seconds(when) for when in WEEK_2026] == [180] + [480] * 6


# ------------------------------------------------------------------ payload check, small corrections


@pytest.mark.parametrize(
    "bad",
    ["00" * 24, "15" * 24, "30" * 23 + "00", "30" * 23 + "1" + "5"],
)
def test_a_payload_with_an_hour_below_the_frost_level_or_zeroed_is_never_sent(schedule, bad):
    payload = {"Time_prg": "0", **{f"DayPrg_{i}": DAY for i in range(7)}, "DayPrg_4": bad}

    with pytest.raises(schedule.SchedulePlanError, match="outside 16-99"):
        schedule.validate_payload(payload)


def test_a_payload_with_levels_from_frost_to_ninety_nine_is_fine(schedule):
    schedule.validate_payload({"Time_prg": "5208", **{f"DayPrg_{i}": "16" * 12 + "99" * 12 for i in range(7)}})
    schedule.validate_payload(REAL_PLAN)


def test_a_holiday_end_with_a_time_zone_is_converted_to_the_local_date(integration, ha):
    entity, cloud = heater(integration, Cloud({("POST", "/holiday"): [ok()]}))

    # 22:30 UTC on the 20th is 00:30 on the 21st in Cyprus.
    run(entity.async_set_holiday(dt.datetime(2026, 12, 20, 22, 30, tzinfo=dt.timezone.utc)))

    assert cloud.requests[0].json == {"end_date": "2026-12-21"}
    assert entity.coordinator.holiday_until[SERIAL] == dt.date(2026, 12, 21)


def test_an_iso_string_with_an_offset_is_converted_too(schedule):
    local = lambda value: value.astimezone(NICOSIA)  # noqa: E731
    end = schedule.resolve_holiday_end("2026-12-20T22:30:00+00:00", dt.date(2026, 12, 10), to_local=local)

    assert end == dt.date(2026, 12, 21)
    naive = schedule.resolve_holiday_end("2026-12-20T22:30:00", dt.date(2026, 12, 10), to_local=local)
    assert naive == dt.date(2026, 12, 20)  # no zone given: the date as written


def test_the_service_schema_matches_services_yaml_and_refuses_fractions(integration, ha):
    schema = vol.Schema(load_full("water_heater").SET_SCHEDULE_SCHEMA)

    for good in (20, 55, 70, "55", 55.0):
        assert schema({"tcomfort": good})["tcomfort"] == int(float(good))
    for bad in (19, 71, 99, 0, 55.5, "55.5", True, "warm", None):
        with pytest.raises(vol.Invalid):
            schema({"tcomfort": bad})
        with pytest.raises(vol.Invalid):
            schema({"window_temperature": bad})


def test_the_read_timer_starts_only_after_the_platforms_are_set_up(integration, ha):
    source = (PKG_DIR / "__init__.py").read_text()
    start = source.index("async def _async_start_entry")
    body = source[start:]
    assert body.index("async_forward_entry_setups") < body.index("async_start_schedule_reads")
