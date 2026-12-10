"""Reading and writing the weekly plan: the plan checks, the empty-plan guard, the request guard."""
from __future__ import annotations

import asyncio
import datetime as dt

import pytest

from conftest import load_full
from helpers_schedule import (
    DAY, NICOSIA, REAL_PLAN, SERIAL, Cloud, build, day, fill, ok, plan_with,
)
from test_api_refresh import Reply


def run(coroutine):
    return asyncio.run(coroutine)


# ------------------------------------------------------------------ plan parsing


def test_the_real_plan_parses_with_monday_first(schedule):
    plan = schedule.parse_plan(plan_with(DayPrg_0=day({7: 55}), DayPrg_6=day({20: 65})))

    assert plan.days[0][7] == 55 and plan.days[0][6] == 30  # DayPrg_0 is Monday
    assert plan.days[6][20] == 65  # DayPrg_6 is Sunday
    assert plan.days[1][6:10] == (60, 60, 60, 60)
    assert (plan.base_temperature, plan.comfort_temperature, plan.time_prg) == (30, 65, "0")


def test_a_plan_round_trips_to_the_same_post_body(schedule):
    assert schedule.parse_plan(REAL_PLAN).payload() == REAL_PLAN


def test_a_flat_plan_has_no_comfort_temperature(schedule):
    flat = {"Time_prg": "0", **{f"DayPrg_{i}": "30" * 24 for i in range(7)}}

    assert schedule.parse_plan(flat).comfort_temperature is None


BAD_DAYS = {
    "empty": "",
    "47 digits": DAY[:-1],
    "49 digits": DAY + "3",
    "letters": "ab" * 24,
    "unicode digits": "٣٠" * 24,
    "spaces": " " * 48,
    "not a string": 3030,
}


@pytest.mark.parametrize("bad", BAD_DAYS.values(), ids=BAD_DAYS.keys())
@pytest.mark.parametrize("key", ["DayPrg_0", "DayPrg_3", "DayPrg_6"])
def test_a_plan_with_one_bad_day_is_not_a_plan(schedule, key, bad):
    with pytest.raises(schedule.SchedulePlanError):
        schedule.parse_plan(plan_with(**{key: bad}))


def test_a_missing_day_is_not_a_plan(schedule):
    raw = dict(REAL_PLAN)
    del raw["DayPrg_4"]

    with pytest.raises(schedule.SchedulePlanError):
        schedule.parse_plan(raw)


@pytest.mark.parametrize("raw", [None, {}, [], "x", {"Time_prg": "0"}])
def test_nothing_or_an_empty_reply_is_not_a_plan(schedule, raw):
    with pytest.raises(schedule.SchedulePlanError):
        schedule.parse_plan(raw)


def test_the_plan_after_an_offline_phase_is_refused(schedule):
    # success: true with empty days (measured after a Wi-Fi outage).
    raw = {"Time_prg": "0", **{f"DayPrg_{i}": "" for i in range(7)}}

    with pytest.raises(schedule.SchedulePlanError, match="empty"):
        schedule.parse_plan(raw)


def test_temperatures_outside_the_heaters_range_are_refused(schedule):
    with pytest.raises(schedule.SchedulePlanError, match="outside 16-70"):
        schedule.parse_plan(plan_with(DayPrg_2=day({5: 99})))
    with pytest.raises(schedule.SchedulePlanError, match="outside 16-70"):
        schedule.parse_plan(plan_with(DayPrg_2=day({5: 15})))
    assert schedule.parse_plan(plan_with(DayPrg_2=day({5: 75})), 20, 80).days[2][5] == 75


def test_the_limits_come_from_the_status_with_fallbacks(schedule):
    assert schedule.limits_from_status({"T_set_min": "25", "T_set_max": "65"}) == (25, 65)
    assert schedule.limits_from_status({}) == (20, 70)
    assert schedule.limits_from_status(None) == (20, 70)
    assert schedule.limits_from_status({"T_set_min": "90", "T_set_max": "30"}) == (20, 70)


# ------------------------------------------------------------------ Time_prg


def test_time_prg_is_the_minute_of_the_week_on_the_clock(schedule):
    at = lambda *args: schedule.time_prg_for(dt.datetime(*args, tzinfo=NICOSIA))  # noqa: E731

    assert at(2026, 12, 7, 0, 0) == "0"  # Monday 00:00
    assert at(2026, 12, 10, 14, 48) == "5208"  # Thursday 14:48, as measured
    assert at(2026, 12, 13, 23, 59) == "10079"  # Sunday 23:59, the last minute


def test_time_prg_follows_the_clock_across_the_summer_time_change(schedule):
    # Cyprus moved clocks forward on Sunday 29 March 2026 at 03:00 (to 04:00).
    before = dt.datetime(2026, 3, 29, 2, 30, tzinfo=NICOSIA)
    after = dt.datetime(2026, 3, 29, 4, 30, tzinfo=NICOSIA)
    assert schedule.time_prg_for(before) == str(6 * 1440 + 2 * 60 + 30)
    assert schedule.time_prg_for(after) == str(6 * 1440 + 4 * 60 + 30)
    # Autumn: 03:30 happens twice on Sunday 25 October and reads the same both times.
    first = dt.datetime(2026, 10, 25, 3, 30, tzinfo=NICOSIA, fold=0)
    second = dt.datetime(2026, 10, 25, 3, 30, tzinfo=NICOSIA, fold=1)
    assert schedule.time_prg_for(first) == schedule.time_prg_for(second) == str(6 * 1440 + 3 * 60 + 30)


# ------------------------------------------------------------------ the empty-plan guard in the client


@pytest.mark.parametrize("bad", BAD_DAYS.values(), ids=BAD_DAYS.keys())
def test_the_client_never_posts_a_plan_with_a_bad_day(bad):
    cloud = Cloud({("POST", "/auto/raw-temperatures"): [ok()]})
    client = build_client(cloud)

    with pytest.raises(load_full("schedule").SchedulePlanError):
        client.set_schedule(SERIAL, plan_with(DayPrg_5=bad))

    assert cloud.requests == []


@pytest.mark.parametrize("payload", [{}, {"Time_prg": "0"}, None, {"DayPrg_0": DAY}])
def test_the_client_never_posts_an_incomplete_plan(payload):
    cloud = Cloud({("POST", "/auto/raw-temperatures"): [ok()]})

    with pytest.raises(load_full("schedule").SchedulePlanError):
        build_client(cloud).set_schedule(SERIAL, payload)

    assert cloud.requests == []


def test_the_client_never_posts_without_time_prg_or_with_extra_keys():
    cloud = Cloud({("POST", "/auto/raw-temperatures"): [ok()]})
    client = build_client(cloud)
    schedule = load_full("schedule")
    no_time = {k: v for k, v in REAL_PLAN.items() if k != "Time_prg"}

    for payload in (no_time, {**REAL_PLAN, "Extra": "1"}, {**REAL_PLAN, "Time_prg": "abc"}):
        with pytest.raises(schedule.SchedulePlanError):
            client.set_schedule(SERIAL, payload)
    assert cloud.requests == []


def build_client(cloud):
    from test_api_refresh import client_with

    return client_with(load_full("api"), cloud)


def test_a_valid_plan_is_posted_as_the_app_does():
    cloud = Cloud({("POST", "/auto/raw-temperatures"): [ok()]})
    client = build_client(cloud)

    client.set_schedule(SERIAL, REAL_PLAN)

    [request] = cloud.requests
    assert (request.method, request.path, request.json) == ("POST", "/auto/raw-temperatures", REAL_PLAN)
    assert request.headers["seriale"] == SERIAL


def test_a_refused_write_raises():
    cloud = Cloud({("POST", "/auto/raw-temperatures"): [ok(False)]})

    with pytest.raises(load_full("api").ThermowattApiError, match="refused"):
        build_client(cloud).set_schedule(SERIAL, REAL_PLAN)


def test_the_plan_is_read_with_get_and_the_serial_header():
    cloud = Cloud({("GET", "/auto/raw-temperatures"): [ok(REAL_PLAN)]})

    assert build_client(cloud).get_schedule(SERIAL) == REAL_PLAN
    assert cloud.requests[0].headers["seriale"] == SERIAL


def test_plan_requests_are_counted_as_their_own_kind():
    cloud = Cloud({
        ("GET", "/auto/raw-temperatures"): [ok(REAL_PLAN)],
        ("POST", "/auto/raw-temperatures"): [ok()],
        ("POST", "/tcomfort"): [ok()],
    })
    client = build_client(cloud)

    client.get_schedule(SERIAL)
    client.set_schedule(SERIAL, REAL_PLAN)
    client.set_tcomfort(SERIAL, 45)

    counts = client.request_counts()
    assert (counts["schedule"], counts["command"], counts["total"]) == (2, 1, 3)
    assert cloud.requests[2].json == {"tcomfort": 45}


# ------------------------------------------------------------------ reading through the coordinator


def read_cloud(*replies):
    return Cloud({("GET", "/auto/raw-temperatures"): list(replies)})


def test_a_read_remembers_the_plan(integration, ha):
    cloud = read_cloud(ok(REAL_PLAN))
    coordinator, client = build(integration, cloud)

    state = run(coordinator.async_read_schedule(SERIAL))

    assert state.plan.days[0][6] == 60 and state.stale is False and state.read_at is not None
    assert cloud.paths == ["GET /auto/raw-temperatures"]


def test_an_empty_reply_keeps_the_last_plan_and_flags_it_stale(integration, ha):
    empty = {"Time_prg": "0", **{f"DayPrg_{i}": "" for i in range(7)}}
    cloud = read_cloud(ok(REAL_PLAN), ok(empty))
    coordinator, client = build(integration, cloud)

    good = run(coordinator.async_read_schedule(SERIAL)).plan
    state = run(coordinator.async_read_schedule(SERIAL))

    assert state.plan is good and state.stale is True and "empty" in state.error


def test_a_failed_read_keeps_the_last_plan_and_waits_before_trying_again(integration, ha):
    cloud = read_cloud(ok(REAL_PLAN), Reply(500))
    coordinator, client = build(integration, cloud)

    good = run(coordinator.async_read_schedule(SERIAL)).plan
    state = run(coordinator.async_read_schedule(SERIAL))

    assert state.plan is good and state.stale is True
    assert state.next_try > state.read_at + 1000


def test_a_good_read_after_a_stale_one_clears_the_flag(integration, ha):
    cloud = read_cloud(Reply(500), ok(REAL_PLAN))
    coordinator, client = build(integration, cloud)

    run(coordinator.async_read_schedule(SERIAL))
    state = run(coordinator.async_read_schedule(SERIAL))

    assert state.stale is False and state.error is None and state.plan is not None


def test_a_plan_outside_the_heaters_limits_is_not_remembered(integration, ha):
    cloud = read_cloud(ok(plan_with(DayPrg_1=day({3: 80}))))
    coordinator, client = build(integration, cloud, status={"T_set_min": "20", "T_set_max": "70"})

    state = run(coordinator.async_read_schedule(SERIAL))

    assert state.plan is None and state.stale is True


@pytest.mark.parametrize("sent", [390, 395, 400, 450])
def test_a_read_is_refused_at_the_soft_and_the_hard_lock(integration, ha, sent):
    cloud = read_cloud(ok(REAL_PLAN))
    coordinator, client = build(integration, cloud)
    fill(client, sent)

    state = run(coordinator.async_read_schedule(SERIAL))

    assert cloud.requests == [] and state.plan is None


def test_a_read_goes_out_just_below_the_soft_lock(integration, ha):
    cloud = read_cloud(ok(REAL_PLAN))
    coordinator, client = build(integration, cloud)
    fill(client, 389)

    state = run(coordinator.async_read_schedule(SERIAL))

    assert len(cloud.requests) == 1 and state.plan is not None


def test_a_rate_limited_account_reads_nothing(integration, ha):
    cloud = read_cloud(ok(REAL_PLAN))
    coordinator, client = build(integration, cloud)
    coordinator.rate_limited = True

    run(coordinator.async_read_schedule(SERIAL))

    assert cloud.requests == []


# ------------------------------------------------------------------ writing through the coordinator


def with_hour(hour, temp):
    def change(plan):
        schedule = load_full("schedule")
        days = [list(d) for d in plan.days]
        days[0][hour] = temp
        return schedule.Plan(tuple(tuple(d) for d in days), plan.time_prg)

    return change


def write_cloud(read=REAL_PLAN, extra=None):
    routes = {
        ("GET", "/auto/raw-temperatures"): [ok(read)],
        ("POST", "/auto/raw-temperatures"): [ok()],
        ("POST", "/tcomfort"): [ok()],
    }
    routes.update(extra or {})
    return Cloud(routes)


def test_a_write_reads_first_then_posts_the_changed_plan(integration, ha):
    cloud = write_cloud()
    coordinator, client = build(integration, cloud)

    assert run(coordinator.async_write_plan(SERIAL, with_hour(12, 55))) is True

    assert cloud.paths == ["GET /auto/raw-temperatures", "POST /auto/raw-temperatures"]
    posted = cloud.requests[1].json
    assert posted["DayPrg_0"][24:26] == "55" and posted["DayPrg_1"] == DAY
    assert posted["Time_prg"] == "5208"  # Thursday 14:48 on the stubbed clock


def test_the_written_plan_is_shown_at_once_and_confirmed_by_one_read_later(integration, ha):
    cloud = write_cloud()
    cloud.routes[("GET", "/auto/raw-temperatures")] = [ok(REAL_PLAN), ok(plan_with(DayPrg_0=day({6: 60, 7: 60, 8: 60, 9: 60, 12: 55, 18: 60, 19: 60, 20: 60, 21: 60, 22: 60, 23: 60})))]
    coordinator, client = build(integration, cloud)

    run(coordinator.async_write_plan(SERIAL, with_hour(12, 55)))

    assert coordinator.schedules[SERIAL].plan.days[0][12] == 55
    [timer] = ha.timers
    assert timer["delay"] == 20 and not timer["cancelled"]
    run(timer["action"](None))
    assert cloud.paths[-1] == "GET /auto/raw-temperatures" and len(cloud.requests) == 3
    assert coordinator.schedules[SERIAL].mismatch is False


def test_a_confirm_read_that_differs_is_reported(integration, ha):
    cloud = write_cloud()
    cloud.routes[("GET", "/auto/raw-temperatures")] = [ok(REAL_PLAN), ok(REAL_PLAN)]
    coordinator, client = build(integration, cloud)

    run(coordinator.async_write_plan(SERIAL, with_hour(12, 55)))
    run(ha.timers[0]["action"](None))

    state = coordinator.schedules[SERIAL]
    assert state.mismatch is True and state.plan.days[0][12] == 30  # the read is the truth


def test_a_second_write_cancels_the_first_confirm_timer(integration, ha):
    cloud = write_cloud()
    cloud.routes[("GET", "/auto/raw-temperatures")] = [ok(REAL_PLAN)]
    coordinator, client = build(integration, cloud)

    run(coordinator.async_write_plan(SERIAL, with_hour(12, 55)))
    run(coordinator.async_write_plan(SERIAL, with_hour(13, 55)))

    assert [t["cancelled"] for t in ha.timers] == [True, False]


def test_a_change_that_changes_nothing_posts_nothing(integration, ha):
    cloud = write_cloud()
    coordinator, client = build(integration, cloud)

    assert run(coordinator.async_write_plan(SERIAL, lambda plan: plan)) is False

    assert cloud.paths == ["GET /auto/raw-temperatures"]


@pytest.mark.parametrize("bad", ["", DAY[:-1], DAY + "3"], ids=["empty", "47", "49"])
def test_a_plan_that_reads_back_empty_or_short_is_never_written_over(integration, ha, bad):
    cloud = write_cloud(read=plan_with(DayPrg_2=bad))
    coordinator, client = build(integration, cloud)

    with pytest.raises(Exception) as raised:
        run(coordinator.async_write_plan(SERIAL, with_hour(12, 55)))

    assert type(raised.value).__name__ == "_HomeAssistantError"
    assert "Nothing was written" in str(raised.value)
    assert cloud.paths == ["GET /auto/raw-temperatures"]


def test_a_change_that_builds_a_short_day_is_never_sent(integration, ha):
    schedule = load_full("schedule")
    cloud = write_cloud()
    coordinator, client = build(integration, cloud)

    def broken(plan):
        days = [list(d) for d in plan.days]
        days[3] = days[3][:-1]  # 23 hours: a 46 digit day
        return schedule.Plan(tuple(tuple(d) for d in days), plan.time_prg)

    with pytest.raises(Exception) as raised:
        run(coordinator.async_write_plan(SERIAL, broken))

    assert "Nothing was written" in str(raised.value)
    assert cloud.paths == ["GET /auto/raw-temperatures"]


@pytest.mark.parametrize("sent", [389, 390, 400, 430])
def test_a_write_is_refused_where_it_could_not_finish_below_the_soft_lock(integration, ha, sent):
    cloud = write_cloud()
    coordinator, client = build(integration, cloud)
    fill(client, sent)

    with pytest.raises(Exception) as raised:
        run(coordinator.async_write_plan(SERIAL, with_hour(12, 55)))

    assert type(raised.value).__name__ == "_HomeAssistantError"
    assert str(sent) in str(raised.value)
    assert cloud.requests == []


def test_a_write_that_fits_below_the_soft_lock_goes_out(integration, ha):
    cloud = write_cloud()
    coordinator, client = build(integration, cloud)
    fill(client, 388)  # read 389, write 390: both start below the soft lock

    assert run(coordinator.async_write_plan(SERIAL, with_hour(12, 55))) is True


def test_a_write_with_tcomfort_needs_room_for_three_requests(integration, ha):
    cloud = write_cloud()
    coordinator, client = build(integration, cloud)
    fill(client, 388)

    with pytest.raises(Exception):
        run(coordinator.async_write_plan(SERIAL, with_hour(12, 55), tcomfort=40))

    assert cloud.requests == []


def test_a_write_respects_a_lower_configured_soft_lock(integration, ha):
    cloud = write_cloud()
    options = {"quota_warn": 100, "quota_soft": 200, "quota_hard": 300}
    coordinator, client = build(integration, cloud, options=options)
    fill(client, 199)

    with pytest.raises(Exception):
        run(coordinator.async_write_plan(SERIAL, with_hour(12, 55)))

    assert cloud.requests == []


def test_a_rate_limited_account_writes_nothing(integration, ha):
    cloud = write_cloud()
    coordinator, client = build(integration, cloud)
    coordinator.rate_limited = True

    with pytest.raises(Exception):
        run(coordinator.async_write_plan(SERIAL, with_hour(12, 55)))

    assert cloud.requests == []


def test_a_quota_that_fills_during_the_write_stops_the_post(integration, ha):
    # Another request pushes the count to the soft lock between the read and the post.
    cloud = write_cloud()
    coordinator, client = build(integration, cloud)
    fill(client, 387)
    original = client.get_schedule

    def read_then_fill(serial):
        result = original(serial)
        fill(client, 390)
        return result

    client.get_schedule = read_then_fill

    with pytest.raises(Exception) as raised:
        run(coordinator.async_write_plan(SERIAL, with_hour(12, 55)))

    assert type(raised.value).__name__ == "_HomeAssistantError"
    assert cloud.paths == ["GET /auto/raw-temperatures"]


def test_tcomfort_is_posted_before_the_plan_and_only_when_it_changes(integration, ha):
    cloud = write_cloud()
    coordinator, client = build(integration, cloud)

    run(coordinator.async_write_plan(SERIAL, with_hour(12, 55), tcomfort=40))
    assert cloud.paths == [
        "GET /auto/raw-temperatures", "POST /tcomfort", "POST /auto/raw-temperatures",
    ]
    assert cloud.requests[1].json == {"tcomfort": 40}

    cloud2 = write_cloud()
    coordinator2, _ = build(integration, cloud2)
    run(coordinator2.async_write_plan(SERIAL, with_hour(12, 55), tcomfort=30))  # already 30
    assert "POST /tcomfort" not in cloud2.paths


def test_a_failed_plan_write_after_tcomfort_says_so(integration, ha):
    cloud = write_cloud(extra={("POST", "/auto/raw-temperatures"): [Reply(500)]})
    coordinator, client = build(integration, cloud)

    with pytest.raises(Exception) as raised:
        run(coordinator.async_write_plan(SERIAL, with_hour(12, 55), tcomfort=40))

    assert "hold temperature was changed to 40" in str(raised.value)


def test_a_refused_tcomfort_stops_before_the_plan(integration, ha):
    cloud = write_cloud(extra={("POST", "/tcomfort"): [Reply(500)]})
    coordinator, client = build(integration, cloud)

    with pytest.raises(Exception):
        run(coordinator.async_write_plan(SERIAL, with_hour(12, 55), tcomfort=40))

    assert "POST /auto/raw-temperatures" not in cloud.paths


def test_time_prg_zero_is_sent_when_asked(integration, ha):
    cloud = write_cloud()
    coordinator, client = build(integration, cloud)

    run(coordinator.async_write_plan(SERIAL, with_hour(12, 55), time_prg="0"))

    assert cloud.requests[1].json["Time_prg"] == "0"


def test_a_write_that_crosses_the_soft_lock_raises_the_repairs_notice(integration, ha):
    cloud = write_cloud()
    coordinator, client = build(integration, cloud)
    fill(client, 388)

    run(coordinator.async_write_plan(SERIAL, with_hour(12, 55)))  # 389 + 1 = 390

    assert ha.issues["quota_E1"]["translation_key"] == "quota_soft"
