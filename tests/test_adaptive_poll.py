"""Adaptive polling: an option, off by default, never worse than the quota allows."""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import time
from datetime import timedelta

import pytest

from conftest import PKG_DIR, load_full
from helpers_schedule import NICOSIA, REAL_PLAN, SERIAL, Cloud, build, fill, ok, plan_with


def run(coroutine):
    return asyncio.run(coroutine)


def at(coordinator, hour, minute=0):
    # 2026-12-10 is a Thursday
    coordinator._local_now = lambda: dt.datetime(2026, 12, 10, hour, minute, tzinfo=NICOSIA)


def adaptive(integration, plan=REAL_PLAN, **options):
    coordinator, client = build(integration, Cloud(), options={"adaptive_poll": True, **options})
    if plan is not None:
        coordinator.schedules[SERIAL].plan = load_full("schedule").parse_plan(plan)
    return coordinator, client


def seconds(coordinator):
    return coordinator.normal_interval().total_seconds()


# ------------------------------------------------------------------ the pure rule


def test_inside_a_comfort_window_polls_fast_and_outside_slowly(schedule):
    plan = schedule.parse_plan(REAL_PLAN)
    when = lambda h: dt.datetime(2026, 12, 10, h, 30, tzinfo=NICOSIA)  # noqa: E731

    def interval(hour):
        return schedule.adaptive_seconds([plan], when(hour), inside=180, outside=480, fallback=300)

    assert [interval(h) for h in (5, 6, 9, 10, 17, 18, 23)] == [480, 180, 180, 480, 480, 180, 180]


def test_the_window_edges_are_whole_hours(schedule):
    plan = schedule.parse_plan(REAL_PLAN)
    ends = dt.datetime(2026, 12, 10, 9, 59, tzinfo=NICOSIA), dt.datetime(2026, 12, 10, 10, 0, tzinfo=NICOSIA)

    assert [schedule.in_comfort_window(plan, moment) for moment in ends] == [True, False]


def test_any_heater_in_a_window_makes_the_poll_fast(schedule):
    flat = schedule.parse_plan({"Time_prg": "0", **{f"DayPrg_{i}": "30" * 24 for i in range(7)}})
    plan = schedule.parse_plan(REAL_PLAN)
    seven = dt.datetime(2026, 12, 10, 7, 0, tzinfo=NICOSIA)

    assert schedule.adaptive_seconds([flat, plan], seven, inside=180, outside=480, fallback=300) == 180
    assert schedule.adaptive_seconds([flat, flat], seven, inside=180, outside=480, fallback=300) == 480


def test_a_flat_plan_has_no_comfort_window(schedule):
    flat = schedule.parse_plan({"Time_prg": "0", **{f"DayPrg_{i}": "45" * 24 for i in range(7)}})

    assert schedule.in_comfort_window(flat, dt.datetime(2026, 12, 10, 7, 0, tzinfo=NICOSIA)) is False


@pytest.mark.parametrize("plans", [[], [None]])
def test_without_a_plan_the_configured_interval_applies(schedule, plans):
    seven = dt.datetime(2026, 12, 10, 7, 0, tzinfo=NICOSIA)

    assert schedule.adaptive_seconds(plans, seven, inside=180, outside=480, fallback=300) == 300


def test_one_heater_without_a_plan_means_the_configured_interval(schedule):
    plan = schedule.parse_plan(REAL_PLAN)
    seven = dt.datetime(2026, 12, 10, 7, 0, tzinfo=NICOSIA)

    assert schedule.adaptive_seconds([plan, None], seven, inside=180, outside=480, fallback=300) == 300


# ------------------------------------------------------------------ the coordinator


def test_it_is_off_by_default_and_the_interval_stays_at_300(integration, ha):
    coordinator, client = build(integration, Cloud())
    coordinator.schedules[SERIAL].plan = load_full("schedule").parse_plan(REAL_PLAN)
    at(coordinator, 7)

    assert seconds(coordinator) == 300
    assert coordinator.update_interval == timedelta(seconds=300)
    coordinator.async_expect_command(SERIAL, {"Cmd": "17"})
    assert seconds(coordinator) == 300  # a command changes nothing either


def test_the_option_is_false_unless_set(integration, ha):
    coordinator, client = build(integration, Cloud(), options={"adaptive_poll": False})
    at(coordinator, 7)
    coordinator.schedules[SERIAL].plan = load_full("schedule").parse_plan(REAL_PLAN)

    assert seconds(coordinator) == 300


@pytest.mark.parametrize(("hour", "expected"), [(5, 480), (6, 180), (9, 180), (10, 480), (14, 480), (18, 180), (23, 180)])
def test_it_follows_the_plan_hour_by_hour(integration, ha, hour, expected):
    coordinator, client = adaptive(integration)
    at(coordinator, hour, 30)

    assert seconds(coordinator) == expected


def test_it_uses_the_configured_interval_until_a_plan_was_read(integration, ha):
    coordinator, client = adaptive(integration, plan=None, poll_interval=420)
    at(coordinator, 7)

    assert seconds(coordinator) == 420


def test_a_command_speeds_polling_up_for_five_minutes_only(integration, ha, monkeypatch):
    coordinator, client = adaptive(integration)
    at(coordinator, 14)
    clock = [1_000_000.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])

    coordinator.async_expect_command(SERIAL, {"Cmd": "17"})

    assert seconds(coordinator) == 60
    clock[0] += 299
    assert seconds(coordinator) == 60
    clock[0] += 2
    assert seconds(coordinator) == 480  # outside a window again


def test_a_poll_applies_the_interval(integration, ha):
    cloud = Cloud({("GET", "/status"): [ok({"T_Avg": "50", "Cmd": "17"})]})
    coordinator, client = build(integration, cloud, options={"adaptive_poll": True})
    coordinator.schedules[SERIAL].plan = load_full("schedule").parse_plan(REAL_PLAN)
    at(coordinator, 7)

    run(coordinator._async_update_data())
    assert coordinator.update_interval == timedelta(seconds=180)

    at(coordinator, 12)
    cloud.routes[("GET", "/status")] = [ok({"T_Avg": "50", "Cmd": "17"})]
    run(coordinator._async_update_data())
    assert coordinator.update_interval == timedelta(seconds=480)


@pytest.mark.parametrize("sent", [370, 380, 389])
def test_above_the_ok_level_it_polls_slowly_with_no_fast_polls(integration, ha, sent):
    coordinator, client = adaptive(integration)
    at(coordinator, 7)  # inside a window: would be 180
    fill(client, sent)

    assert seconds(coordinator) == 480
    coordinator.async_expect_command(SERIAL, {"Cmd": "17"})
    assert seconds(coordinator) == 480


def test_at_the_ok_level_just_below_the_warning_it_is_still_fast(integration, ha):
    coordinator, client = adaptive(integration)
    at(coordinator, 7)
    fill(client, 369)

    assert seconds(coordinator) == 180


def test_the_token_is_renewed_early_enough_for_the_slowest_interval(integration, ha):
    plain, plain_client = build(integration, Cloud())
    fast, fast_client = build(integration, Cloud(), options={"adaptive_poll": True})
    slow, slow_client = build(integration, Cloud(), options={"adaptive_poll": True, "poll_interval": 900})

    assert plain_client.refresh_margin == 360
    assert fast_client.refresh_margin == 540
    assert slow_client.refresh_margin == 960


def test_backoff_after_an_error_still_wins_and_recovery_returns_to_the_adaptive_interval(integration, ha):
    cloud = Cloud({("GET", "/status"): [ok({"T_Avg": "50", "Cmd": "17"})]})
    coordinator, client = build(integration, cloud, options={"adaptive_poll": True})
    coordinator.schedules[SERIAL].plan = load_full("schedule").parse_plan(REAL_PLAN)
    at(coordinator, 7)
    coordinator.update_interval = timedelta(seconds=1920)  # as after repeated errors

    run(coordinator._async_update_data())

    assert coordinator.update_interval == timedelta(seconds=180)


# ------------------------------------------------------------------ the options form and the text


def test_the_options_form_offers_the_switch_and_it_is_off_unless_saved_on(config_flow):
    from test_holiday import good, options_flow

    form = run(options_flow(config_flow).async_step_init(None))
    schema = form["data_schema"]

    assert schema(good())["adaptive_poll"] is False
    assert schema(good(adaptive_poll=True))["adaptive_poll"] is True


def test_the_option_is_translated_with_its_numbers(ha):
    options = json.loads((PKG_DIR / "translations" / "en.json").read_text())["options"]["step"]["init"]

    assert options["data"]["adaptive_poll"] == "Adaptive polling"
    for number in ("180", "480", "60"):
        assert number in options["data_description"]["adaptive_poll"]


# ------------------------------------------------------------------ the README's request math


def simulated_polls(schedule, plan_text):
    """Status polls in one day, stepping through it the way the coordinator does."""
    plan = schedule.parse_plan(plan_text)
    moment = dt.datetime(2026, 12, 10, 0, 0, tzinfo=NICOSIA)
    end = moment + dt.timedelta(days=1)
    polls = 0
    while moment < end:
        step = schedule.adaptive_seconds([plan], moment, inside=180, outside=480, fallback=300)
        moment += dt.timedelta(seconds=step)
        polls += 1
    return polls


def test_the_documented_poll_counts_hold_for_the_real_plan(schedule):
    # 10 comfort hours: 10 h at 180 s (200 polls) and 14 h at 480 s (105 polls), as the README table says (305).
    assert abs(simulated_polls(schedule, REAL_PLAN) - 305) <= 2


def test_the_documented_break_even_is_where_the_math_says(schedule):
    flat = {"Time_prg": "0", **{f"DayPrg_{i}": "30" * 24 for i in range(7)}}
    assert abs(simulated_polls(schedule, flat) - 180) <= 2
    eight = {"Time_prg": "0", **{f"DayPrg_{i}": "30" * 16 + "60" * 8 for i in range(7)}}
    assert abs(simulated_polls(schedule, eight) - 280) <= 2
