"""Fix round 2 of the weekly schedule: frost hours are shown but never edited, a half written hold
is only forgiven when the plan shows it, and the tests for the mutants that survived round 1."""
from __future__ import annotations

import asyncio
import datetime as dt

import pytest

from conftest import _Store, load_full
from helpers_schedule import DAY, DEVICES, NICOSIA, REAL_PLAN, SERIAL, STATUS, Cloud, build, day, heater, ok, plan_with
from test_api_refresh import Reply, client_with
from test_coordinator import Entry, Hass
from test_schedule_ha import sensor_for, validation_error, write_cloud


def run(coroutine):
    return asyncio.run(coroutine)


FROST = plan_with(DayPrg_2=day({3: 16}))  # Wednesday 03:00 at 16 C, below the heater's 20 C minimum
MONDAY = dt.datetime(2026, 12, 7, 8, 30)
WEDNESDAY = dt.datetime(2026, 12, 9, 3, 30)


# ------------------------------------------------------------------ 1. frost hours: read yes, edit no


def test_a_write_over_a_plan_with_frost_hours_is_refused_after_the_read_alone(integration, ha):
    entity, cloud = heater(integration, write_cloud(FROST))

    with pytest.raises(Exception) as raised:
        run(entity.async_set_schedule(monday="07:00-09:00"))

    assert validation_error(raised)
    assert "frost hours below 20" in str(raised.value) and "Thermowatt app first" in str(raised.value)
    assert cloud.paths == ["GET /auto/raw-temperatures"]
    assert ha.timers == []


def test_a_hold_change_over_a_plan_with_frost_hours_sends_no_tcomfort(integration, ha):
    entity, cloud = heater(integration, write_cloud(FROST))

    with pytest.raises(Exception) as raised:
        run(entity.async_set_schedule(tcomfort=45))

    assert validation_error(raised)
    assert cloud.paths == ["GET /auto/raw-temperatures"]


def test_the_frost_limit_is_the_heaters_own_minimum_and_20_when_unknown(integration, ha):
    below = plan_with(DayPrg_2=day({3: 17}))
    # T_set_min 18: a 17 C hour is a frost hour, a 18 C hour is not.
    entity, cloud = heater(integration, write_cloud(below), status={**STATUS, "T_set_min": "18"})
    with pytest.raises(Exception) as raised:
        run(entity.async_set_schedule(monday="07:00-09:00"))
    assert validation_error(raised) and "below 18" in str(raised.value)
    assert cloud.paths == ["GET /auto/raw-temperatures"]

    entity, cloud = heater(integration, write_cloud(plan_with(DayPrg_2=day({3: 18}))), status={**STATUS, "T_set_min": "18"})
    assert run(entity.async_set_schedule(monday="07:00-09:00")) is None
    assert cloud.paths == ["GET /auto/raw-temperatures", "POST /auto/raw-temperatures"]

    # No T_set_min in /status: 20 C.
    entity, cloud = heater(integration, write_cloud(plan_with(DayPrg_2=day({3: 19}))), status={})
    with pytest.raises(Exception) as raised:
        run(entity.async_set_schedule(monday="07:00-09:00"))
    assert validation_error(raised) and "below 20" in str(raised.value)
    assert cloud.paths == ["GET /auto/raw-temperatures"]


def test_a_plan_with_frost_hours_is_still_read_and_remembered(integration, ha):
    coordinator, client = build(integration, write_cloud(FROST))

    state = run(coordinator.async_read_schedule(SERIAL))

    assert state.plan is not None and state.plan.days[2][3] == 16 and state.stale is False


def test_base_temperature_and_windows_ignore_the_frost_hours(schedule):
    plan = schedule.parse_plan(FROST, 20, 70)

    assert plan.has_frost_hours is True
    assert plan.base_temperature == 30 and plan.comfort_temperature == 60
    described = schedule.describe_plan(plan)
    assert described["base_temperature"] == 30
    assert described["monday"] == "06:00-10:00, 18:00-24:00"
    assert described["wednesday"] == "none"  # that day is 30 C all day but one 16 C hour: no window
    assert described["hourly"]["wednesday"][3] == 16
    assert schedule.in_comfort_window(plan, MONDAY) is True
    assert schedule.in_comfort_window(plan, dt.datetime(2026, 12, 7, 12, 30)) is False  # 30 C is the base, not a window
    assert schedule.in_comfort_window(plan, WEDNESDAY) is False  # the frost hour is not a window either


def test_the_frost_limit_of_a_plan_follows_the_status_range(schedule):
    assert schedule.parse_plan(FROST).has_frost_hours is True  # default limit 20
    assert schedule.parse_plan(FROST, 16, 70).has_frost_hours is False
    assert schedule.parse_plan(FROST, 15, 70).base_temperature == 16
    assert schedule.parse_plan(REAL_PLAN).has_frost_hours is False


def test_adaptive_polling_uses_the_fallback_while_a_plan_holds_frost_hours(schedule):
    frost, normal = schedule.parse_plan(FROST), schedule.parse_plan(REAL_PLAN)

    def seconds(plans):
        return schedule.adaptive_seconds(plans, MONDAY, inside=180, outside=480, fallback=300)

    assert seconds([normal]) == 180
    assert seconds([frost]) == 300
    assert seconds([normal, frost]) == 300


def test_the_sensor_says_when_a_plan_cannot_be_edited(integration, sensor, ha):
    entity, _ = sensor_for(integration, sensor, FROST)
    attrs = entity.extra_state_attributes

    assert attrs["editable"] is False and "frost" in attrs["edit_note"].lower()
    assert attrs["base_temperature"] == 30 and attrs["monday"] == "06:00-10:00, 18:00-24:00"

    entity, _ = sensor_for(integration, sensor, REAL_PLAN)
    assert entity.extra_state_attributes["editable"] is True
    assert "edit_note" not in entity.extra_state_attributes


# ------------------------------------------------------------------ 2. a half write is only forgiven when the plan shows it


def half_write_cloud(*reads):
    return Cloud({
        ("GET", "/auto/raw-temperatures"): [ok(plan) for plan in reads],
        ("POST", "/tcomfort"): [ok()],
        ("POST", "/auto/raw-temperatures"): [Reply(500)],
    })


HOLD_45 = plan_with(**{f"DayPrg_{i}": "45" * 6 + "60" * 4 + "45" * 8 + "60" * 6 for i in range(7)})
HINT = "Hold temperature set to 45 °C, plan still at 30 °C, run the change again"


def test_a_recheck_that_still_shows_the_old_plan_keeps_the_hint(integration, ha):
    entity, cloud = heater(integration, half_write_cloud(REAL_PLAN, REAL_PLAN, REAL_PLAN, HOLD_45))
    state = entity.coordinator.schedules[SERIAL]
    with pytest.raises(Exception):
        run(entity.async_set_schedule(tcomfort=45))
    assert state.pending_hold == 45

    run(ha.timers[-1]["action"](None))  # the cloud still has the old plan: the hold did not reach the plan

    assert state.stale is True and HINT in state.error
    assert state.plan.base_temperature == 30 and state.pending_hold == 45
    attrs = load_full("schedule").describe_plan(state.plan)
    assert attrs["base_temperature"] == 30
    # A later read that shows the hold clears it.
    run(entity.coordinator.async_read_schedule(SERIAL))
    run(entity.coordinator.async_read_schedule(SERIAL))
    assert state.stale is False and state.error is None and state.pending_hold is None
    assert state.plan.base_temperature == 45


def test_a_recheck_that_shows_the_hold_clears_the_flag(integration, ha):
    entity, cloud = heater(integration, half_write_cloud(REAL_PLAN, HOLD_45))
    state = entity.coordinator.schedules[SERIAL]
    with pytest.raises(Exception):
        run(entity.async_set_schedule(tcomfort=45))

    run(ha.timers[-1]["action"](None))

    assert state.stale is False and state.error is None and state.pending_hold is None


def test_running_the_change_again_successfully_ends_the_hint(integration, ha):
    cloud = Cloud({
        ("GET", "/auto/raw-temperatures"): [ok(REAL_PLAN)],
        ("POST", "/tcomfort"): [ok()],
        ("POST", "/auto/raw-temperatures"): [Reply(500), ok()],
    })
    entity, cloud = heater(integration, cloud)
    state = entity.coordinator.schedules[SERIAL]
    with pytest.raises(Exception):
        run(entity.async_set_schedule(tcomfort=45))
    run(ha.timers[-1]["action"](None))
    assert HINT in state.error

    run(entity.async_set_schedule(tcomfort=45))

    assert state.stale is False and state.error is None and state.pending_hold is None


# ------------------------------------------------------------------ 3. mutants that survived round 1


def test_changed_days_are_left_out_of_the_hold_check(integration, ha):
    """M2: Monday's window at 50 C is replaced in the same call, so it may sit under the new 55 C hold."""
    plan = plan_with(DayPrg_0=day({8: 50}))
    entity, cloud = heater(integration, write_cloud(plan))

    run(entity.async_set_schedule(monday="07:00-09:00", tcomfort=55))

    assert cloud.paths == ["GET /auto/raw-temperatures", "POST /tcomfort", "POST /auto/raw-temperatures"]
    assert cloud.requests[2].json["DayPrg_0"] == day({7: 60, 8: 60}, base=55)


def test_the_write_path_ends_the_parse_failure_backoff(integration, ha):
    """M4: a good plan read by a write resets the count of invalid plans."""
    coordinator, client = build(integration, write_cloud())
    coordinator.schedules[SERIAL].parse_failures = 3

    run(coordinator.async_write_plan(SERIAL, lambda plan: load_full("schedule").apply_changes(plan, {0: [(7, 8)]})))

    assert coordinator.schedules[SERIAL].parse_failures == 0


def test_a_half_write_cancels_the_confirm_timer_that_was_pending(integration, ha):
    """M6: one timer left, not two."""
    cloud = Cloud({
        ("GET", "/auto/raw-temperatures"): [ok(REAL_PLAN)],
        ("POST", "/tcomfort"): [ok()],
        ("POST", "/auto/raw-temperatures"): [ok(), Reply(500)],
    })
    entity, cloud = heater(integration, cloud)
    run(entity.async_set_schedule(monday="07:00-09:00"))
    assert [t["delay"] for t in ha.timers] == [20]

    with pytest.raises(Exception):
        run(entity.async_set_schedule(tcomfort=45))

    assert [(t["delay"], t["cancelled"]) for t in ha.timers] == [(20, True), (180, False)]


class _TwoHeaters(Cloud):
    """GET /auto/raw-temperatures answers per heater (the `seriale` header)."""

    def __init__(self, per_serial):
        super().__init__()
        self.per_serial = per_serial

    def request(self, method, url, headers=None, json=None, data=None, **kwargs):
        path = url.split("/api/v1", 1)[1]
        self.requests.append(type("R", (), {"method": method, "path": path, "json": json, "headers": headers or {}}))
        return self.per_serial[(headers or {})["seriale"]]


def test_each_heater_has_its_own_retry_delay_and_the_shortest_one_wins(integration, ha):
    """M5: S1 returns invalid plans again and again (long backoff), S2 has a plain network error (30 min)."""
    zeroed = {"Time_prg": "0", **{f"DayPrg_{i}": "00" * 24 for i in range(7)}}
    cloud = _TwoHeaters({"S1": ok(zeroed), "S2": Reply(500)})
    client = client_with(load_full("api"), cloud)
    devices = [*DEVICES, {"seriale": "S2", "nome": "Second", "type": "TMEC"}]
    coordinator = integration.ThermowattCoordinator(Hass(), Entry(), client, devices, _Store(None, 1, "key"))
    coordinator.data = {"S1": dict(STATUS), "S2": dict(STATUS)}
    coordinator.schedules["S1"].parse_failures = 4

    run(coordinator.async_start_schedule_reads())

    assert coordinator.schedules["S1"].parse_failures == 5 and coordinator.schedules["S2"].parse_failures == 0
    assert [timer["delay"] for timer in ha.timers] == [1800]  # not the 6 h that S1 alone would get


def test_a_good_second_heater_does_not_shorten_the_first_ones_backoff(integration, ha):
    zeroed = {"Time_prg": "0", **{f"DayPrg_{i}": "00" * 24 for i in range(7)}}
    cloud = _TwoHeaters({"S1": ok(zeroed), "S2": ok(REAL_PLAN)})
    client = client_with(load_full("api"), cloud)
    devices = [*DEVICES, {"seriale": "S2", "nome": "Second", "type": "TMEC"}]
    coordinator = integration.ThermowattCoordinator(Hass(), Entry(), client, devices, _Store(None, 1, "key"))
    coordinator.data = {"S1": dict(STATUS), "S2": dict(STATUS)}
    coordinator.schedules["S1"].parse_failures = 4

    run(coordinator.async_start_schedule_reads())

    assert [timer["delay"] for timer in ha.timers] == [21600]


# ------------------------------------------------------------------ 4. small corrections


def test_a_write_that_waited_for_the_lock_looks_at_rate_limiting_again(integration, ha):
    cloud = write_cloud()
    coordinator, client = build(integration, cloud)
    schedule = load_full("schedule")

    async def go():
        async with coordinator._schedule_lock(SERIAL):
            task = asyncio.ensure_future(
                coordinator.async_write_plan(SERIAL, lambda plan: schedule.apply_changes(plan, {0: [(7, 8)]}))
            )
            await asyncio.sleep(0)  # the write passed its first check and now waits for the lock
            coordinator.rate_limited = True
        return await task

    with pytest.raises(Exception) as raised:
        run(go())

    assert "rate limiting" in str(raised.value)
    assert cloud.paths == []
    assert coordinator.schedules[SERIAL].plan is None


def test_a_window_temperature_that_changes_nothing_is_refused(schedule):
    plan = schedule.parse_plan(REAL_PLAN)

    with pytest.raises(schedule.SchedulePlanError, match="window_temperature"):
        schedule.apply_changes(plan, {}, window_temperature=55, tcomfort=40)
    with pytest.raises(schedule.SchedulePlanError, match="window_temperature"):
        schedule.apply_changes(plan, {}, window_temperature=55)
    # Used when weekdays come along, or when it lifts the windows above a raised hold.
    assert schedule.apply_changes(plan, {0: [(7, 8)]}, window_temperature=55).days[0][7] == 55
    assert schedule.apply_changes(plan, {}, window_temperature=70, tcomfort=65).comfort_temperature == 70


def test_the_service_reports_a_useless_window_temperature_before_any_write(integration, ha):
    entity, cloud = heater(integration, write_cloud())

    with pytest.raises(Exception) as raised:
        run(entity.async_set_schedule(tcomfort=40, window_temperature=55))

    assert validation_error(raised) and "window_temperature" in str(raised.value)
    assert cloud.paths == ["GET /auto/raw-temperatures"]


def test_no_timer_is_set_once_shutdown_has_started(integration, ha):
    cloud = Cloud({
        ("GET", "/auto/raw-temperatures"): [ok(REAL_PLAN)],
        ("POST", "/tcomfort"): [ok()],
        ("POST", "/auto/raw-temperatures"): [ok(), Reply(500)],
    })
    coordinator, client = build(integration, cloud)
    schedule = load_full("schedule")
    run(coordinator.async_shutdown())

    run(coordinator._async_schedule_tick())  # a tick that was already running when the entry unloaded
    assert cloud.paths == [] and ha.timers == []

    run(coordinator.async_write_plan(SERIAL, lambda plan: schedule.apply_changes(plan, {0: [(7, 8)]})))
    assert ha.timers == []  # no confirm read after the write

    with pytest.raises(Exception):
        run(coordinator.async_write_plan(SERIAL, lambda plan: schedule.apply_changes(plan, {}, tcomfort=45), tcomfort=45))
    assert ha.timers == []  # no recheck after the half write

    coordinator.async_expect_command(SERIAL, {"Cmd": "1"})
    assert ha.timers == []


def test_a_confirm_read_that_fires_after_shutdown_sends_nothing(integration, ha):
    cloud = write_cloud()
    coordinator, client = build(integration, cloud)
    run(coordinator.async_shutdown())

    run(coordinator._async_confirm_schedule(SERIAL, None))

    assert cloud.paths == [] and ha.timers == []


# ------------------------------------------------------------------ 4. delta review: hold hint and frost edge cases


def hold_cloud():
    return Cloud({
        ("GET", "/auto/raw-temperatures"): [ok(REAL_PLAN)],
        ("POST", "/tcomfort"): [ok(), ok()],
        ("POST", "/auto/raw-temperatures"): [Reply(500), ok()],
    })


def test_a_half_written_hold_can_be_set_back_to_the_plans_base(integration, ha):
    entity, cloud = heater(integration, hold_cloud())
    state = entity.coordinator.schedules[SERIAL]
    with pytest.raises(Exception):
        run(entity.async_set_schedule(tcomfort=45))
    assert state.pending_hold == 45

    run(entity.async_set_schedule(tcomfort=30))  # the plan still says 30, but the heater holds 45

    assert cloud.paths.count("POST /tcomfort") == 2
    assert state.pending_hold is None and state.stale is False and state.error is None


def test_a_plan_only_write_after_a_half_written_hold_keeps_the_hint(integration, ha):
    entity, cloud = heater(integration, hold_cloud())
    state = entity.coordinator.schedules[SERIAL]
    with pytest.raises(Exception):
        run(entity.async_set_schedule(tcomfort=45))

    run(entity.async_set_schedule(monday="07:00-09:00"))  # writes the plan at base 30, the heater still holds 45

    assert cloud.paths.count("POST /tcomfort") == 1
    assert state.pending_hold == 45 and state.stale is True
    assert "Hold temperature set to 45 °C, plan still at 30 °C" in state.error


def test_a_frost_hour_on_the_changed_day_itself_is_refused_after_the_read(integration, ha):
    frost_monday = plan_with(DayPrg_0=day({3: 16}))
    entity, cloud = heater(integration, write_cloud(frost_monday))

    with pytest.raises(Exception) as raised:
        run(entity.async_set_schedule(monday="07:00-09:00"))

    assert validation_error(raised)
    assert cloud.paths == ["GET /auto/raw-temperatures"]


def test_hours_exactly_at_the_heaters_minimum_are_the_base_not_frost(schedule):
    at_minimum = plan_with(**{f"DayPrg_{i}": "20" * 6 + "60" * 4 + "20" * 8 + "60" * 6 for i in range(7)})
    plan = schedule.parse_plan(at_minimum, 20, 70)

    assert plan.has_frost_hours is False
    assert plan.base_temperature == 20 and plan.comfort_temperature == 60
