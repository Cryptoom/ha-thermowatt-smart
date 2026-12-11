"""`confirmed` is false until a read returns the plan that was written, also across a restart."""
from __future__ import annotations

import asyncio
import json

from conftest import load_full
from helpers_schedule import REAL_PLAN, SERIAL, Cloud, build, day, ok, plan_with
from test_schedule_api import with_hour, write_cloud

NEW = plan_with(DayPrg_0=day({6: 60, 7: 60, 8: 60, 9: 60, 12: 55, 18: 60, 19: 60, 20: 60, 21: 60, 22: 60, 23: 60}))


def run(coroutine):
    return asyncio.run(coroutine)


def written(integration, ha, *reads):
    cloud = write_cloud()
    cloud.routes[("GET", "/auto/raw-temperatures")] = [ok(REAL_PLAN), *[ok(r) for r in reads]]
    coordinator, client = build(integration, cloud)
    run(coordinator.async_write_plan(SERIAL, with_hour(12, 55)))
    return coordinator, cloud


def test_a_fresh_plan_is_confirmed_because_nothing_was_written(integration, ha):
    coordinator, client = build(integration, Cloud())

    assert coordinator.schedules[SERIAL].confirmed is True


def test_right_after_a_write_nothing_is_confirmed_yet(integration, ha):
    coordinator, cloud = written(integration, ha)

    state = coordinator.schedules[SERIAL]
    assert state.mismatch is False and state.written is not None
    assert state.confirmed is False


def test_the_sensor_attribute_is_false_right_after_a_write(integration, sensor, ha):
    coordinator, cloud = written(integration, ha)

    assert sensor.ThermowattScheduleSensor(coordinator, SERIAL).extra_state_attributes["confirmed"] is False


def test_the_confirm_read_that_shows_the_plan_confirms_and_clears_it(integration, ha):
    coordinator, cloud = written(integration, ha, NEW)

    run(ha.timers[0]["action"](None))

    state = coordinator.schedules[SERIAL]
    assert (state.confirmed, state.written, state.mismatch) == (True, None, False)


def test_the_cloud_answering_with_the_old_plan_seven_seconds_later_stays_unconfirmed(integration, ha):
    coordinator, cloud = written(integration, ha, REAL_PLAN, NEW)

    run(ha.timers[0]["action"](None))
    state = coordinator.schedules[SERIAL]
    assert (state.confirmed, state.mismatch) == (False, True)
    assert state.written is not None  # still waiting for a read that shows it

    run(coordinator.async_read_schedule(SERIAL))  # a later regular read, the cloud has caught up
    assert (state.confirmed, state.mismatch, state.written) == (True, False, None)


def test_the_written_plan_is_saved_and_dropped_from_the_store_once_confirmed(integration, ha):
    coordinator, cloud = written(integration, ha, NEW)
    saved = json.loads(json.dumps(coordinator.export_state()))
    assert saved["written_plans"] == {SERIAL: {**NEW, "Time_prg": "5208"}}

    run(ha.timers[0]["action"](None))

    assert coordinator.export_state()["written_plans"] == {}


def test_a_reload_before_the_confirm_read_is_compared_by_the_first_read_after_start(integration, ha):
    coordinator, cloud = written(integration, ha)
    saved = json.loads(json.dumps(coordinator.export_state()))

    restart_cloud = write_cloud(read=NEW)  # the heater shows what was written
    fresh, _ = build(integration, restart_cloud)
    fresh.restore_state(saved)
    assert fresh.schedules[SERIAL].confirmed is False  # restored, not yet read

    run(fresh.async_read_schedule(SERIAL))  # the startup read

    state = fresh.schedules[SERIAL]
    assert (state.confirmed, state.written, state.mismatch) == (True, None, False)


def test_a_startup_read_that_shows_another_plan_keeps_it_unconfirmed(integration, ha):
    coordinator, cloud = written(integration, ha)
    saved = json.loads(json.dumps(coordinator.export_state()))

    fresh, _ = build(integration, write_cloud(read=REAL_PLAN))
    fresh.restore_state(saved)
    run(fresh.async_read_schedule(SERIAL))

    state = fresh.schedules[SERIAL]
    assert (state.confirmed, state.mismatch) == (False, True)
    assert state.written is not None
    assert fresh.export_state()["written_plans"]  # still remembered


def test_a_second_write_replaces_the_remembered_plan(integration, ha):
    coordinator, cloud = written(integration, ha)
    first = coordinator.schedules[SERIAL].written

    cloud.routes[("GET", "/auto/raw-temperatures")] = [ok(REAL_PLAN)]
    run(coordinator.async_write_plan(SERIAL, with_hour(13, 50)))

    assert coordinator.schedules[SERIAL].written != first
    assert coordinator.schedules[SERIAL].written.days[0][13] == 50


def test_damaged_saved_plans_are_ignored(integration, ha):
    coordinator, client = build(integration, Cloud())
    for junk in ({"written_plans": []}, {"written_plans": {SERIAL: "x"}}, {"written_plans": {SERIAL: {"Time_prg": "0"}}},
                 {"written_plans": {"other": REAL_PLAN}}, {"written_plans": {SERIAL: {**REAL_PLAN, "DayPrg_0": "00" * 24}}}):
        coordinator.restore_state(junk)

    assert coordinator.schedules[SERIAL].written is None


def test_a_failed_write_leaves_nothing_to_confirm(integration, ha):
    from test_api_refresh import Reply

    cloud = write_cloud(extra={("POST", "/auto/raw-temperatures"): [Reply(500)]})
    coordinator, client = build(integration, cloud)

    try:
        run(coordinator.async_write_plan(SERIAL, with_hour(12, 55)))
    except Exception:  # noqa: BLE001
        pass

    assert coordinator.schedules[SERIAL].written is None
    assert coordinator.schedules[SERIAL].confirmed is True
