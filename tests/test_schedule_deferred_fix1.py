"""P42 fix round 1: held set_schedule calls, the points the two reviews found."""
from __future__ import annotations

import pytest

from helpers_schedule import REAL_PLAN, SERIAL, day, fill, ok, plan_with
from test_api_refresh import Reply
from test_schedule_deferred import (  # noqa: F401  (clock is a fixture)
    RAW, SPACING, START, clock, deferred_timer, fire, make, open_event, routes, run, sent, written_plan,
)

QUOTA = {"quota_warn": 200, "quota_soft": 230, "quota_hard": 250}
FROST_PLAN = plan_with(DayPrg_2=day({3: 18}))  # one hour below the heater's minimum (20)


def issue(ha):
    return next(value for key, value in ha.issues.items() if "command_dropped" in key)


# ------------------------------------------------------------------ 1. frost plan is refused at the call


def test_a_plan_with_frost_hours_is_refused_at_the_call_like_the_direct_path(integration, ha, clock):
    cloud = routes({("GET", "/auto/raw-temperatures"): [ok(FROST_PLAN)]})
    entity, cloud = make(integration, cloud, read_plan=True)
    open_event(entity, clock)

    with pytest.raises(Exception, match="frost hours"):
        run(entity.async_set_schedule(monday="06:00-08:00"))

    assert entity.coordinator.deferred_state(SERIAL) == ([], None)
    assert not [t for t in ha.timers if t["delay"] > 100 and not t["cancelled"]]


# ------------------------------------------------------------------ 2. a failed read does not use up the spacing


@pytest.mark.parametrize("reply", [Reply(500), Reply(200, None)])
def test_a_failed_plan_read_when_the_held_plan_goes_out_gives_the_spacing_back(integration, ha, clock, reply):
    cloud = routes({("GET", "/auto/raw-temperatures"): [reply]})
    entity, cloud = make(integration, cloud)
    open_event(entity, clock)
    run(entity.async_set_schedule(monday="06:00-08:00"))

    fire(ha, clock)

    assert sent(cloud) == ["POST /eco"]  # nothing was claimed, nothing written
    assert entity.coordinator._event_start == {SERIAL: START}  # the old event, not a new one


def test_a_programming_error_before_any_request_gives_the_spacing_back(integration, ha, clock):
    entity, cloud = make(integration)
    open_event(entity, clock)
    run(entity.async_set_schedule(monday="06:00-08:00"))

    def broken(serial):
        raise RuntimeError("bug")

    entity.coordinator.client.get_schedule = broken
    fire(ha, clock)

    assert entity.coordinator._event_start == {SERIAL: START}
    assert any("command_dropped" in key for key in ha.issues)


def test_a_programming_error_after_the_hold_went_out_keeps_the_event_open(integration, ha, clock):
    entity, cloud = make(integration)
    open_event(entity, clock)
    run(entity.async_set_schedule(tcomfort=40))

    def broken(serial, payload):
        raise RuntimeError("bug")

    entity.coordinator.client.set_schedule = broken
    fire(ha, clock)

    assert any(r.path == "/tcomfort" for r in cloud.requests)
    assert entity.coordinator._event_start == {SERIAL: START + SPACING}  # the hold went out: the heater may have switched


# ------------------------------------------------------------------ 3. the notice must not say "not changed" after a half write


def test_a_half_written_hold_says_the_heater_may_have_changed(integration, ha, clock):
    entity, cloud = make(integration, routes({RAW: [Reply(404)]}))
    open_event(entity, clock)
    run(entity.async_set_schedule(tcomfort=40))

    fire(ha, clock)

    assert any(r.path == "/tcomfort" for r in cloud.requests)  # the hold went out
    shown = issue(ha)
    assert shown["translation_key"] == "command_dropped_maybe_changed"
    assert "hold temperature" in shown["translation_placeholders"]["reason"]


def test_a_dropped_plan_that_never_left_keeps_the_text_that_the_heater_was_not_changed(integration, ha, clock):
    entity, cloud = make(integration, routes({RAW: [Reply(404)]}))
    open_event(entity, clock)
    run(entity.async_set_schedule(monday="06:00-08:00"))

    fire(ha, clock)

    assert issue(ha)["translation_key"] == "command_dropped"


def test_the_notice_texts_exist_and_say_what_they_mean():
    import json
    import pathlib

    en = json.loads(
        (pathlib.Path(__file__).parent.parent / "custom_components/thermowatt_smart/translations/en.json").read_text()
    )["issues"]
    assert "was not changed" in en["command_dropped"]["description"]
    maybe = en["command_dropped_maybe_changed"]["description"]
    assert "may have been changed" in maybe and "was not changed" not in maybe
    assert "{kinds}" in maybe and "{reason}" in maybe


# ------------------------------------------------------------------ 4. gaps the mutants found


def test_a_half_write_in_the_held_path_keeps_the_event_open_and_flags_the_plan(integration, ha, clock):
    entity, cloud = make(integration, routes({RAW: [Reply(404)]}))
    open_event(entity, clock)
    run(entity.async_set_schedule(tcomfort=40))

    fire(ha, clock)

    assert entity.coordinator._event_start == {SERIAL: START + SPACING}  # the hold may have switched the heater
    state = entity.coordinator.schedules[SERIAL]
    assert state.pending_hold == 40 and state.stale is True


def test_three_held_calls_on_three_days_all_arrive(integration, ha, clock):
    entity, cloud = make(integration)
    open_event(entity, clock)
    run(entity.async_set_schedule(monday="06:00-08:00"))
    run(entity.async_set_schedule(tuesday="07:00-09:00"))
    run(entity.async_set_schedule(wednesday="08:00-10:00"))

    fire(ha, clock)

    payload = written_plan(cloud)
    assert payload["DayPrg_0"] == day({6: 60, 7: 60})
    assert payload["DayPrg_1"] == day({7: 60, 8: 60})
    assert payload["DayPrg_2"] == day({8: 60, 9: 60})


def test_a_held_tcomfort_counts_for_the_room_below_the_soft_lock(integration, ha, clock):
    entity, cloud = make(integration, **QUOTA)
    open_event(entity, clock)
    fill(entity.coordinator.client, 227, age=0.0)
    run(entity.async_set_schedule(tcomfort=40))  # 227 + 3 reaches the soft lock exactly: accepted
    fill(entity.coordinator.client, 228, age=0.0)

    with pytest.raises(Exception, match="soft limit"):
        run(entity.async_set_schedule(monday="06:00-08:00"))  # no tcomfort of its own, but 228 + 3 > 230

    assert entity.coordinator.deferred_state(SERIAL)[0] == ["schedule"]


def test_holding_a_schedule_call_writes_the_entity_state(integration, ha, clock):
    entity, cloud = make(integration)
    open_event(entity, clock)
    before = getattr(entity, "states_written", 0)

    run(entity.async_set_schedule(monday="06:00-08:00"))

    assert getattr(entity, "states_written", 0) == before + 1


# ------------------------------------------------------------------ 5. confirmed and pending while a plan is held


def test_the_schedule_sensor_is_not_confirmed_while_a_plan_is_held(integration, sensor, ha, clock):
    entity, cloud = make(integration, read_plan=True)
    coordinator = entity.coordinator
    shown = sensor.ThermowattScheduleSensor(coordinator, SERIAL)
    assert shown.extra_state_attributes["confirmed"] is True
    assert shown.extra_state_attributes["pending"] is False
    open_event(entity, clock)
    updates = coordinator.listener_updates

    run(entity.async_set_schedule(monday="06:00-08:00"))

    assert coordinator.listener_updates > updates  # the sensor is told
    assert shown.extra_state_attributes["confirmed"] is False
    assert shown.extra_state_attributes["pending"] is True


def test_after_sending_the_sensor_is_pending_false_and_unconfirmed_until_read_back(integration, sensor, ha, clock):
    entity, cloud = make(integration, read_plan=True)
    coordinator = entity.coordinator
    shown = sensor.ThermowattScheduleSensor(coordinator, SERIAL)
    open_event(entity, clock)
    run(entity.async_set_schedule(monday="06:00-08:00"))
    updates = coordinator.listener_updates

    fire(ha, clock)

    assert coordinator.listener_updates > updates
    assert shown.extra_state_attributes["pending"] is False
    assert shown.extra_state_attributes["confirmed"] is False  # written, not yet read back


def test_after_the_plan_is_dropped_the_sensor_is_confirmed_again_and_not_pending(integration, sensor, ha, clock):
    entity, cloud = make(integration, routes({RAW: [Reply(404)]}), read_plan=True)
    coordinator = entity.coordinator
    shown = sensor.ThermowattScheduleSensor(coordinator, SERIAL)
    open_event(entity, clock)
    run(entity.async_set_schedule(monday="06:00-08:00"))
    updates = coordinator.listener_updates

    fire(ha, clock)

    assert coordinator.listener_updates > updates
    assert shown.extra_state_attributes["pending"] is False
    assert shown.extra_state_attributes["confirmed"] is True  # the old plan is what the heater has


# ------------------------------------------------------------------ 6. window_temperature across held calls


def test_a_window_temperature_raised_by_an_earlier_call_is_the_level_of_later_calls_without_one(
    integration, ha, clock
):
    entity, cloud = make(integration)
    open_event(entity, clock)
    run(entity.async_set_schedule(monday="06:00-08:00", window_temperature=65))  # above the plan's 60
    run(entity.async_set_schedule(tuesday="06:00-08:00"))  # no value: the highest level now in the plan

    fire(ha, clock)

    payload = written_plan(cloud)
    assert payload["DayPrg_0"] == day({6: 65, 7: 65})
    assert payload["DayPrg_1"] == day({6: 65, 7: 65})


def test_the_readme_describes_the_window_temperature_of_held_calls_correctly():
    import pathlib

    text = (pathlib.Path(__file__).parent.parent / "README.md").read_text()
    assert "not an earlier call's value" not in text
    assert "a level raised by an earlier call" in text


# ------------------------------------------------------------------ 7. the call says which plan it was checked against


def test_a_refusal_at_the_call_names_the_plan_it_was_checked_against(integration, ha, clock):
    entity, cloud = make(integration, read_plan=True)
    open_event(entity, clock)

    with pytest.raises(Exception, match=r"against the plan read at \d\d:\d\d"):
        run(entity.async_set_schedule(tcomfort=65))


def test_the_readme_says_that_without_a_read_plan_the_check_comes_when_sending():
    import pathlib

    text = (pathlib.Path(__file__).parent.parent / "README.md").read_text()
    assert "no plan has been read yet" in text
    assert "`pending`" in text


# ------------------------------------------------------------------ delta review: fix 1 follow-ups


def test_a_frost_refusal_at_the_call_names_the_plan_it_was_checked_against(integration, ha, clock):
    cloud = routes({("GET", "/auto/raw-temperatures"): [ok(FROST_PLAN)]})
    entity, cloud = make(integration, cloud, read_plan=True)
    open_event(entity, clock)

    with pytest.raises(Exception, match=r"frost hours.*against the plan read at \d\d:\d\d"):
        run(entity.async_set_schedule(monday="06:00-08:00"))


def test_a_programming_error_after_the_hold_request_left_keeps_the_event_open(integration, ha, clock):
    entity, cloud = make(integration)
    open_event(entity, clock)
    run(entity.async_set_schedule(tcomfort=40))
    real = entity.coordinator.client.set_tcomfort

    def sent_then_broken(serial, value):
        real(serial, value)
        raise RuntimeError("bug after the request")

    entity.coordinator.client.set_tcomfort = sent_then_broken
    fire(ha, clock)

    assert any(r.path == "/tcomfort" for r in cloud.requests)  # the request did go out
    assert entity.coordinator._event_start == {SERIAL: START + SPACING}  # so the spacing is not handed back
    assert issue(ha)["translation_key"] == "command_dropped_maybe_changed"


def test_a_programming_error_after_a_direct_request_left_keeps_the_event(integration, ha, clock):
    # The held path keeps its event through event_open; the direct path relies on the finally clause.
    entity, cloud = make(integration)
    real = entity.coordinator.client.set_tcomfort

    def sent_then_broken(serial, value):
        real(serial, value)
        raise RuntimeError("bug after the request")

    entity.coordinator.client.set_tcomfort = sent_then_broken
    with pytest.raises(RuntimeError):
        run(entity.async_set_schedule(tcomfort=40))

    assert any(r.path == "/tcomfort" for r in cloud.requests)
    assert SERIAL in entity.coordinator._event_start  # the heater may have switched: the spacing runs
