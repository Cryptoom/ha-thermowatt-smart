"""Fix round 2 for P41: stale rollback base, unload during a batch, repair notice clearing, probe floor, unclear send errors, owner sequences."""
from __future__ import annotations

import logging
import time

import pytest

from helpers_schedule import SERIAL, Cloud, build, fill, ok
from test_api_refresh import Reply
from test_command_spacing import START, SPACING, clock, deferred_timer, make, routes, run, sent  # noqa: F401
from test_quota_fixes import locked as hard_locked
from test_quota_fixes import TWO
from test_coordinator import build as cbuild, poll, reading


def limit():
    return Reply(200, {"success": False, "error": "Daily request limit exceeded"})


def last_fire(ha, coordinator):
    timers = [t for t in ha.timers if not t["cancelled"] and getattr(t["action"], "func", None) == coordinator._async_fire_deferred]
    return timers[-1]


# ------------------------------------------------------------------ N1: the rollback base does not outlive its batch


def test_the_rollback_base_is_cleared_after_a_clean_batch_and_a_later_drop_restores_the_right_value(integration, ha, clock):
    entity, cloud = make(integration, routes({("POST", "/auto"): [ok(), limit()]}), command_spacing_minutes=15)
    c = entity.coordinator
    run(entity.async_set_operation_mode("manual"))
    clock(300)
    run(entity.async_set_operation_mode("auto"))
    clock(900)
    run(last_fire(ha, c)["action"](None))
    assert c._held_base == {}
    clock(4000)
    run(entity.async_set_operation_mode("eco"))
    eco_cmd = entity.status["Cmd"]
    clock(4300)
    run(entity.async_set_operation_mode("auto"))
    clock(4900)

    run(last_fire(ha, c)["action"](None))  # /auto gets the limit reply

    assert entity.status["Cmd"] == eco_cmd


def test_a_new_hold_starts_from_what_is_shown_now_not_from_an_old_base(integration, ha, clock):
    entity, cloud = make(integration, command_spacing_minutes=15)
    c = entity.coordinator
    run(entity.async_set_operation_mode("eco"))
    c._held_base[SERIAL] = {"Cmd": "stale"}  # left over from an earlier batch
    shown = entity.status["Cmd"]
    clock(300)

    run(entity.async_set_operation_mode("auto"))

    assert c._held_base[SERIAL]["Cmd"] == shown


# ------------------------------------------------------------------ N2: unloading during a batch


def test_unloading_while_a_batch_is_sent_drops_the_rest_silently(integration, ha, clock, caplog):
    entity, cloud = make(integration)
    run(entity.async_set_operation_mode("eco"))
    clock(300)
    run(entity.async_set_operation_mode("manual"))
    run(entity.async_set_temperature(temperature=65))
    clock(SPACING)
    c = entity.coordinator
    ha.issues.clear()
    state = {"n": 0}

    async def exec_job(func, *args):
        state["n"] += 1
        if state["n"] == 1:
            await c.async_shutdown()  # the entry is unloaded while the first request is in flight
        return func(*args)

    c.hass.async_add_executor_job = exec_job
    entity.hass.async_add_executor_job = exec_job
    run(deferred_timer(ha)["action"](None))

    assert sent(cloud) == ["POST /eco", "POST /manual"]  # only the request that was already in flight
    assert not [key for key in ha.issues if "command_dropped" in key]


def test_a_cloud_refusal_after_the_unload_creates_no_notice(integration, ha, clock):
    entity, cloud = make(integration)
    c = entity.coordinator
    run(c.async_shutdown())
    ha.issues.clear()

    c._cloud_refused_from_thread(__import__("thermowatt_full_under_test").ThermowattRateLimitError("x", daily=True))

    assert c.rate_limited is False and ha.issues == {}


# ------------------------------------------------------------------ N3: the notice clears itself


def drop_one(integration, ha, clock):
    entity, cloud = make(integration, quota_warn=200, quota_soft=230, quota_hard=250)
    run(entity.async_set_operation_mode("eco"))
    clock(300)
    run(entity.async_set_operation_mode("manual"))
    clock(SPACING)
    fill(entity.coordinator.client, 240)
    run(deferred_timer(ha)["action"](None))
    assert any("command_dropped" in key for key in ha.issues)
    entity.coordinator.client._sent.clear()
    return entity, cloud


def test_the_dropped_notice_clears_after_a_later_command_goes_out(integration, ha, clock):
    entity, cloud = drop_one(integration, ha, clock)
    clock(SPACING * 3)

    run(entity.async_set_operation_mode("auto"))

    assert not [key for key in ha.issues if "command_dropped" in key]


def test_the_dropped_notice_clears_after_a_successful_poll(integration, ha, clock):
    entity, cloud = drop_one(integration, ha, clock)
    cloud.routes[("GET", "/status")] = [ok({"T_Avg": "50", "Cmd": "17", "T_SetPoint": "55"})]

    run(entity.coordinator._async_update_data())

    assert not [key for key in ha.issues if "command_dropped" in key]


# ------------------------------------------------------------------ M3: a probe read is followed by a full poll no sooner than the base interval


def test_after_a_probe_read_at_the_hard_limit_the_next_poll_is_not_sooner_than_the_base_interval(integration, ha):
    coordinator, client, session, store = cbuild(
        integration, ha, status=[reading("17"), reading("17"), reading("65")], devices=TWO
    )
    poll(coordinator)
    hard_locked(coordinator, client)
    now = time.time()
    kinds = [kind for _, kind in client._sent]
    client._sent.clear()  # the old requests leave the 24 h window in about 100 s: a short lock pause
    client._sent.extend((now - 86400 + 100 + i * 0.001, kind) for i, kind in enumerate(kinds))
    coordinator._next_probe = now - 1

    poll(coordinator)

    assert coordinator._hard_lock_pause() is not None and coordinator._hard_lock_pause() < 600
    assert coordinator.update_interval >= coordinator.base_interval


# ------------------------------------------------------------------ point 6: unclear errors keep the event, clear rejections release it


@pytest.mark.parametrize("reply", [Reply(502, {}), Reply(500, {})], ids=["502", "500"])
def test_an_unclear_send_error_keeps_the_event_open(integration, ha, clock, reply):
    entity, cloud = make(integration, routes({("POST", "/eco"): [reply]}))

    with pytest.raises(Exception):
        run(entity.async_set_operation_mode("eco"))
    clock(300)
    run_ok = routes()
    cloud.routes[("POST", "/auto")] = run_ok.routes[("POST", "/auto")]
    run(entity.async_set_operation_mode("auto"))

    assert sent(cloud) == ["POST /eco"]  # the event stayed open: the second command is held, not sent
    assert entity.coordinator.deferred_state(SERIAL)[0] == ["mode"]


def test_a_network_error_keeps_the_event_open(integration, ha, clock):
    import requests

    entity, cloud = make(integration)
    real = cloud.request

    def boom(method, url, **kwargs):
        raise requests.ConnectionError("down")

    cloud.request = boom
    with pytest.raises(Exception):
        run(entity.async_set_operation_mode("eco"))
    cloud.request = real
    clock(300)
    run(entity.async_set_operation_mode("auto"))

    assert entity.coordinator.deferred_state(SERIAL)[0] == ["mode"]


@pytest.mark.parametrize(
    "reply", [Reply(400, {}), Reply(404, {}), Reply(200, {"success": False, "error": "nope"}), Reply(429, {})],
    ids=["400", "404", "success-false", "429"],
)
def test_a_clear_rejection_releases_the_event(integration, ha, clock, reply):
    entity, cloud = make(integration, routes({("POST", "/eco"): [reply]}))

    with pytest.raises(Exception):
        run(entity.async_set_operation_mode("eco"))

    assert entity.coordinator._event_start == {}


def test_the_quota_guard_refusing_before_any_request_releases_the_event(integration, ha, clock):
    entity, cloud = make(integration, quota_warn=200, quota_soft=230, quota_hard=250)
    fill(entity.coordinator.client, 240)
    calls = []

    def once(command):  # passes the check in the entity, refused again under the lock
        calls.append(command)
        return None if len(calls) == 1 else "refused under the lock"

    entity.coordinator.command_refusal = once
    with pytest.raises(Exception):
        run(entity.async_set_operation_mode("eco"))

    assert entity.coordinator._event_start == {}
    assert sent(cloud) == []


def test_an_unclear_error_of_a_held_command_keeps_the_new_event(integration, ha, clock):
    entity, cloud = make(integration, routes({("POST", "/manual"): [Reply(502, {})]}))
    run(entity.async_set_operation_mode("eco"))
    clock(300)
    run(entity.async_set_operation_mode("manual"))
    clock(SPACING)

    run(deferred_timer(ha)["action"](None))

    assert entity.coordinator._event_start[SERIAL] == START + SPACING


def test_a_clear_rejection_of_a_held_command_gives_the_old_event_back(integration, ha, clock):
    entity, cloud = make(integration, routes({("POST", "/manual"): [Reply(404, {})]}))
    run(entity.async_set_operation_mode("eco"))
    clock(300)
    run(entity.async_set_operation_mode("manual"))
    clock(SPACING)

    run(deferred_timer(ha)["action"](None))

    assert entity.coordinator._event_start[SERIAL] == START


# ------------------------------------------------------------------ the owner's real sequences with a 15 minute spacing


def record(c):
    log = []
    orig = c.send_command

    def wrapped(command, func, *args):
        log.append((round(time.time() - START), command))
        return orig(command, func, *args)

    c.send_command = wrapped
    return log


def test_owner_automation_a_manual_then_setpoint_two_seconds_later_then_an_hour_later_setpoint_and_auto(integration, ha, clock):
    entity, cloud = make(integration, command_spacing_minutes=15)
    log = record(entity.coordinator)
    run(entity.async_set_operation_mode("manual"))
    clock(2)
    run(entity.async_set_temperature(temperature=65))
    clock(3600)
    run(entity.async_set_temperature(temperature=55))
    clock(3601)
    run(entity.async_set_operation_mode("auto"))

    assert log == [(0, "manual"), (2, "temperature"), (3600, "temperature"), (3601, "auto")]
    assert entity.current_operation == "auto"
    assert entity.coordinator.deferred_state(SERIAL) == ([], None)


def test_owner_automation_b_manual_then_the_previous_mode_back_after_15_minutes(integration, ha, clock):
    entity, cloud = make(integration, command_spacing_minutes=15)
    c = entity.coordinator
    log = record(c)
    run(entity.async_set_operation_mode("manual"))
    clock(600)
    run(entity.async_set_operation_mode("eco"))  # the previous mode, back too early: held to 900
    assert c.deferred_state(SERIAL)[1] == START + 900
    assert entity.current_operation == "eco"  # shown as requested meanwhile
    clock(900)
    run(last_fire(ha, c)["action"](None))

    assert log == [(0, "manual"), (900, "eco")]
    assert sent(cloud) == ["POST /manual", "POST /eco"]
    assert entity.current_operation == "eco"
    assert c._event_start[SERIAL] == START + 900


@pytest.mark.parametrize("reply, kept", [(Reply(502, {}), True), (Reply(404, {}), False)], ids=["unclear-502", "clear-404"])
def test_a_failed_plan_write_keeps_the_event_only_when_it_is_unclear(integration, ha, clock, reply, kept):
    from test_schedule_api import with_hour, write_cloud

    cloud = write_cloud()
    cloud.routes[("POST", "/auto/raw-temperatures")] = [reply]
    coordinator, client = build(integration, cloud)

    with pytest.raises(Exception):
        run(coordinator.async_write_plan(SERIAL, with_hour(12, 55)))

    assert (SERIAL in coordinator._event_start) is kept


# ------------------------------------------------------------------ fix 2b: gaps found by the delta review


def test_a_command_queued_during_a_batch_and_then_dropped_restores_the_value_that_went_out(integration, ha, clock):
    entity, cloud = make(integration, routes({("POST", "/auto"): [limit()]}), command_spacing_minutes=15)
    c = entity.coordinator
    run(entity.async_set_operation_mode("eco"))
    clock(300)
    run(entity.async_set_operation_mode("manual"))
    manual_cmd = entity.status["Cmd"]
    clock(900)
    state = {"n": 0}

    async def exec_job(func, *args):
        state["n"] += 1
        if state["n"] == 1:
            await entity.async_set_operation_mode("auto")  # queued while the batch is in flight
        return func(*args)

    c.hass.async_add_executor_job = exec_job
    entity.hass.async_add_executor_job = exec_job
    run(last_fire(ha, c)["action"](None))

    assert sent(cloud) == ["POST /eco", "POST /manual", "POST /auto"]
    assert entity.status["Cmd"] == manual_cmd  # the heater is in manual: the queued auto never went out
    assert c._held_base == {}


def test_a_partly_dropped_batch_keeps_the_dropped_notice(integration, ha, clock):
    entity, cloud = make(integration, routes({("POST", "/manual"): [ok(), limit()]}))
    run(entity.async_set_operation_mode("eco"))
    clock(300)
    run(entity.async_set_operation_mode("manual"))
    run(entity.async_set_temperature(temperature=65))
    clock(SPACING)

    run(deferred_timer(ha)["action"](None))

    assert sent(cloud) == ["POST /eco", "POST /manual", "POST /manual"]  # the mode went out, the setpoint was refused
    assert any("command_dropped" in key for key in ha.issues)


def api_error_name(integration, reply, call):
    cloud = routes({("POST", "/eco"): [reply], ("GET", "/status"): [reply]})
    coordinator, client = build(integration, cloud)
    with pytest.raises(Exception) as caught:
        call(client)
    return type(caught.value).__name__


def test_an_unreadable_reply_is_an_unclear_error(integration, ha):
    name = api_error_name(integration, Reply(200, None), lambda client: client.get_status(SERIAL))

    assert name == "ThermowattUncertainError"


@pytest.mark.parametrize("code", [301, 302])
def test_a_redirect_is_an_unclear_error(integration, ha, code):
    name = api_error_name(integration, Reply(code, {}), lambda client: client.set_mode(SERIAL, "eco"))

    assert name == "ThermowattUncertainError"


@pytest.mark.parametrize("code", [400, 404])
def test_a_4xx_reply_is_a_clear_rejection(integration, ha, code):
    name = api_error_name(integration, Reply(code, {}), lambda client: client.set_mode(SERIAL, "eco"))

    assert name == "ThermowattApiError"
