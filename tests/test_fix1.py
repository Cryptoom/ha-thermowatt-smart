"""Fix round 1 for P41: one lock for every request path, the poll floor, ordered batches, rollback of held commands."""
from __future__ import annotations

import logging
from datetime import timedelta

import pytest

from helpers_schedule import SERIAL, Cloud, build, fill, ok
from test_api_refresh import Reply
from test_command_spacing import START, SPACING, clock, deferred_timer, make, routes, run, sent  # noqa: F401
from test_schedule_api import with_hour, write_cloud


def limit():
    return Reply(200, {"success": False, "error": "Daily request limit exceeded"})


def too_many():
    return Reply(429, {"error": "Too many requests"}, {"Retry-After": "30"})


def locked(coordinator, ha):
    assert coordinator.rate_limited is True
    assert coordinator._cloud_next_poll is not None and coordinator._cloud_next_poll > START
    assert any("rate_limit" in key for key in ha.issues)


# ------------------------------------------------------------------ 1. one lock for every request path


@pytest.mark.parametrize("reply", [limit, too_many], ids=["daily-200-body", "http-429"])
def test_a_limit_reply_to_a_command_locks_the_account_like_a_poll(integration, ha, clock, reply):
    entity, cloud = make(integration, routes({("POST", "/eco"): [reply()]}))

    with pytest.raises(Exception):
        run(entity.async_set_operation_mode("eco"))
    locked(entity.coordinator, ha)
    clock(5)
    with pytest.raises(Exception):
        run(entity.async_set_operation_mode("auto"))

    assert sent(cloud) == ["POST /eco"]  # the second command never left


def test_a_daily_limit_on_a_command_pauses_polls_for_the_hour(integration, ha, clock):
    entity, cloud = make(integration, routes({("POST", "/eco"): [limit()]}))

    with pytest.raises(Exception):
        run(entity.async_set_operation_mode("eco"))

    assert entity.coordinator.update_interval >= timedelta(seconds=3600)


def test_the_rest_of_a_held_batch_is_not_sent_after_a_limit_reply(integration, ha, clock):
    entity, cloud = make(integration, routes({("POST", "/manual"): [limit()]}))
    run(entity.async_set_operation_mode("eco"))
    clock(300)
    run(entity.async_set_operation_mode("manual"))
    run(entity.async_set_temperature(temperature=65))
    assert entity.coordinator.deferred_state(SERIAL)[0] == ["mode", "setpoint"]
    clock(SPACING)
    cloud.routes[("POST", "/manual")] = [limit()]

    run(deferred_timer(ha)["action"](None))

    assert sent(cloud) == ["POST /eco", "POST /manual"]  # the setpoint request was not sent
    locked(entity.coordinator, ha)


def test_a_limit_reply_to_a_plan_read_locks_the_account(integration, ha, clock):
    cloud = Cloud({("GET", "/auto/raw-temperatures"): [limit()]})
    coordinator, client = build(integration, cloud)

    run(coordinator.async_read_schedule(SERIAL))

    locked(coordinator, ha)


def test_a_limit_reply_to_a_plan_write_locks_the_account(integration, ha, clock):
    cloud = write_cloud()
    cloud.routes[("POST", "/auto/raw-temperatures")] = [limit()]
    coordinator, client = build(integration, cloud)

    with pytest.raises(Exception):
        run(coordinator.async_write_plan(SERIAL, with_hour(12, 55)))

    locked(coordinator, ha)


def test_a_limit_reply_to_the_first_plan_read_of_a_write_locks_the_account(integration, ha, clock):
    cloud = write_cloud()
    cloud.routes[("GET", "/auto/raw-temperatures")] = [limit()]
    coordinator, client = build(integration, cloud)

    with pytest.raises(Exception):
        run(coordinator.async_write_plan(SERIAL, with_hour(12, 55)))

    locked(coordinator, ha)


# ------------------------------------------------------------------ 2. the backoff never goes below the base interval


def test_a_failing_poll_never_schedules_a_status_read_sooner_than_the_base_interval(integration, ha):
    coordinator, client = build(integration, Cloud())
    coordinator.update_interval = timedelta(seconds=60)  # a lock pause

    for _ in range(5):
        coordinator._back_off(None)
        assert coordinator.update_interval >= coordinator.base_interval


def test_a_failing_poll_after_a_short_lock_pause_floors_a_retry_after_too(integration, ha):
    coordinator, client = build(integration, Cloud(), options={"poll_interval": 900})
    coordinator.update_interval = timedelta(seconds=60)

    coordinator._back_off(30)

    assert coordinator.update_interval >= timedelta(seconds=900)


# ------------------------------------------------------------------ 3. batches keep the order of the requests


def test_a_command_issued_while_a_batch_is_sent_goes_out_after_it(integration, ha, clock):
    entity, cloud = make(integration)
    run(entity.async_set_operation_mode("eco"))
    clock(300)
    run(entity.async_set_operation_mode("manual"))
    run(entity.async_set_temperature(temperature=65))
    clock(SPACING)
    coordinator = entity.coordinator
    timers_before = len(ha.timers)
    state = {"n": 0}

    async def exec_job(func, *args):
        state["n"] += 1
        if state["n"] == 1:  # the first batch request is in flight: the user sets auto
            await entity.async_set_operation_mode("auto")
        return func(*args)

    coordinator.hass.async_add_executor_job = exec_job
    entity.hass.async_add_executor_job = exec_job
    run(deferred_timer(ha)["action"](None))

    assert sent(cloud) == ["POST /eco", "POST /manual", "POST /manual", "POST /auto"]
    assert coordinator.deferred_state(SERIAL) == ([], None)
    assert coordinator._event_start[SERIAL] == START + SPACING  # one event, no second one opened
    fires = [t for t in ha.timers[timers_before:] if getattr(t["action"], "func", None) == coordinator._async_fire_deferred]
    assert fires == []  # no second batch timer


# ------------------------------------------------------------------ 5. a dropped held command rolls the display back


def hold_two(entity, clock, cloud):
    run(entity.async_set_operation_mode("eco"))
    entity.shown = dict(entity.status)  # what the heater shows after the event that went out
    clock(300)
    run(entity.async_set_operation_mode("manual"))
    run(entity.async_set_temperature(temperature=65))
    assert entity.status["T_SetPoint"] == "65"


def shows_the_confirmed_state(entity):
    entity._handle_coordinator_update()  # what the coordinator's listener update does
    assert {key: entity.status.get(key) for key in entity.shown} == entity.shown
    assert entity._manual_setpoint == 55


def test_a_held_command_dropped_by_a_limit_reply_restores_the_confirmed_display(integration, ha, clock, caplog):
    entity, cloud = make(integration, routes({("POST", "/manual"): [limit()]}))
    hold_two(entity, clock, cloud)
    clock(SPACING)

    with caplog.at_level(logging.WARNING):
        run(deferred_timer(ha)["action"](None))

    shows_the_confirmed_state(entity)
    assert "dropped" in caplog.text and "setpoint" in caplog.text


def test_a_held_command_dropped_at_the_quota_guard_restores_the_display(integration, ha, clock):
    entity, cloud = make(integration, quota_warn=200, quota_soft=230, quota_hard=250)
    hold_two(entity, clock, cloud)
    clock(SPACING)
    fill(entity.coordinator.client, 240)  # past the soft lock: eco and manual are refused at send time

    run(deferred_timer(ha)["action"](None))

    shows_the_confirmed_state(entity)


def test_held_commands_dropped_on_shutdown_restore_the_display_and_are_logged(integration, ha, clock, caplog):
    entity, cloud = make(integration)
    hold_two(entity, clock, cloud)

    with caplog.at_level(logging.WARNING):
        run(entity.coordinator.async_shutdown())

    shows_the_confirmed_state(entity)
    assert "dropped" in caplog.text and "mode" in caplog.text


def test_a_dropped_held_command_raises_a_repair_issue_until_the_next_command_goes_out(integration, ha, clock):
    entity, cloud = make(integration, routes({("POST", "/manual"): [limit()]}))
    hold_two(entity, clock, cloud)
    clock(SPACING)
    run(deferred_timer(ha)["action"](None))

    assert any("command_dropped" in key for key in ha.issues)


# ------------------------------------------------------------------ 4. old entries keep their old quota numbers


def test_an_entry_that_never_stored_thresholds_keeps_the_old_effective_numbers(quota):
    got = quota.thresholds_from_options({})

    assert (got.warn, got.soft, got.hard) == (370, 390, 400)


def test_an_entry_with_damaged_thresholds_also_keeps_the_old_numbers(quota):
    got = quota.thresholds_from_options({"quota_warn": 500, "quota_soft": 100, "quota_hard": 50})

    assert (got.warn, got.soft, got.hard) == (370, 390, 400)


def test_a_new_entry_is_created_with_the_new_numbers_stored(quota):
    options = quota.new_entry_options()
    got = quota.thresholds_from_options(options)

    assert options == {"quota_warn": 200, "quota_soft": 230, "quota_hard": 250}
    assert (got.warn, got.soft, got.hard) == (200, 230, 250)


def test_the_coordinator_of_an_old_entry_without_numbers_uses_the_old_hard_lock(integration, ha):
    from test_coordinator import Entry
    from test_api_refresh import client_with

    coordinator, client = build(integration, Cloud())
    coordinator.config_entry.options.pop("quota_hard", None)
    coordinator.config_entry.options.pop("quota_soft", None)
    coordinator.config_entry.options.pop("quota_warn", None)
    fill(client, 300)

    assert coordinator.quota_limits.hard == 400 and coordinator.quota_level() == "ok"


# ------------------------------------------------------------------ rollback details


def test_a_command_of_the_batch_that_went_out_keeps_its_values_when_a_later_one_is_dropped(integration, ha, clock):
    entity, cloud = make(integration, routes({("POST", "/manual"): [ok(), limit()]}))
    hold_two(entity, clock, cloud)
    clock(SPACING)

    run(deferred_timer(ha)["action"](None))

    assert sent(cloud) == ["POST /eco", "POST /manual", "POST /manual"]
    assert entity.status["Cmd"] == "9"  # the mode request went out: the heater is in manual
    assert entity.status["T_SetPoint"] == "55"  # the setpoint request did not


def test_the_display_goes_back_to_what_the_heater_reported_last_not_to_a_stale_value(integration, ha, clock):
    entity, cloud = make(integration)
    hold_two(entity, clock, cloud)
    coordinator = entity.coordinator
    reading = dict(entity.status, T_SetPoint="57", Cmd="3")  # a poll: the heater was changed to 57 in the app
    coordinator._hold_commanded({SERIAL: reading}, set())
    assert reading["T_SetPoint"] == "65"  # still shown as held
    coordinator.data = {SERIAL: reading}  # the poll's data is what is shown now

    run(coordinator.async_shutdown())

    assert coordinator.data[SERIAL]["T_SetPoint"] == "57"
    assert coordinator._held_base == {}


def test_a_timer_that_fires_before_the_spacing_has_ended_waits_again(integration, ha, clock):
    entity, cloud = make(integration)
    hold_two(entity, clock, cloud)
    clock(SPACING - 120)  # the wall clock stepped back after the timer was set
    timers_before = len(ha.timers)

    run(deferred_timer(ha)["action"](None))

    assert sent(cloud) == ["POST /eco"]
    assert entity.coordinator.deferred_state(SERIAL)[0] == ["mode", "setpoint"]
    assert len(ha.timers) == timers_before + 1 and ha.timers[-1]["delay"] > 100
