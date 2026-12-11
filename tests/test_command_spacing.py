"""One switching event per heater every 30 minutes (Thermowatt support, 11.12.2026)."""
from __future__ import annotations

import asyncio
import json
import logging
import time

import pytest

from conftest import PKG_DIR
from helpers_schedule import REAL_PLAN, SERIAL, Cloud, build, fill, heater, ok

START = 1_800_000_000.0
SPACING = 1800
STATUS = {"T_Avg": "50", "Cmd": "17", "T_SetPoint": "55", "T_set_min": "20", "T_set_max": "70"}


def run(coroutine):
    return asyncio.run(coroutine)


def routes(more=None):
    base = {(m, p): [ok()] for m, p in (
        ("POST", "/manual"), ("POST", "/auto"), ("POST", "/eco"), ("POST", "/off"), ("POST", "/holiday"),
    )}
    base[("GET", "/auto/raw-temperatures")] = [ok(REAL_PLAN)]
    base[("POST", "/auto/raw-temperatures")] = [ok()]
    base[("POST", "/tcomfort")] = [ok()]
    base.update(more or {})
    return Cloud(base)


@pytest.fixture
def clock(monkeypatch):
    now = [START]
    monkeypatch.setattr(time, "time", lambda: now[0])

    def move(to):
        now[0] = START + to

    return move


def make(integration, cloud=None, **options):
    entity, cloud = heater(integration, cloud or routes(), options=options or None, status=dict(STATUS))
    return entity, cloud


def sent(cloud):
    return [p for p in cloud.paths if p.startswith("POST")]


def deferred_timer(ha):
    return next(t for t in ha.timers if t["delay"] > 100 and not t["cancelled"])


# ------------------------------------------------------------------ events and groups


def test_the_first_write_goes_out_at_once_and_opens_an_event(integration, ha, clock):
    entity, cloud = make(integration)

    run(entity.async_set_operation_mode("eco"))

    assert sent(cloud) == ["POST /eco"]
    assert entity.coordinator._event_start == {SERIAL: START}
    assert entity.extra_state_attributes["deferred_commands"] == []
    assert entity.extra_state_attributes["deferred_until"] is None


def test_mode_and_setpoint_two_seconds_apart_are_one_event_and_both_go_out(integration, ha, clock):
    entity, cloud = make(integration)

    run(entity.async_set_operation_mode("manual"))
    clock(2)
    run(entity.async_set_temperature(temperature=65))

    assert sent(cloud) == ["POST /manual", "POST /manual"]
    assert cloud.requests[-1].json == {"T_SetPoint": 65}
    assert entity.coordinator._event_start == {SERIAL: START}  # the second did not open a new event


def test_the_group_window_edge_is_inclusive_of_119_and_exclusive_of_120(integration, ha, clock):
    entity, cloud = make(integration)
    run(entity.async_set_operation_mode("eco"))

    clock(119)
    run(entity.async_set_operation_mode("auto"))
    assert sent(cloud) == ["POST /eco", "POST /auto"]

    clock(120)
    run(entity.async_set_operation_mode("eco"))
    assert sent(cloud) == ["POST /eco", "POST /auto"]
    assert entity.coordinator.deferred_state(SERIAL)[0] == ["mode"]


def test_a_later_pair_after_the_spacing_is_a_new_event_and_goes_out_at_once(integration, ha, clock):
    entity, cloud = make(integration)
    run(entity.async_set_operation_mode("manual"))
    clock(2)
    run(entity.async_set_temperature(temperature=65))

    clock(SPACING + 100)
    run(entity.async_set_temperature(temperature=55))
    clock(SPACING + 102)
    run(entity.async_set_operation_mode("auto"))

    assert sent(cloud) == ["POST /manual", "POST /manual", "POST /manual", "POST /auto"]
    assert entity.coordinator._event_start == {SERIAL: START + SPACING + 100}
    assert entity.coordinator.deferred_state(SERIAL) == ([], None)


def test_the_spacing_ends_exactly_at_1800_seconds(integration, ha, clock):
    entity, cloud = make(integration)
    run(entity.async_set_operation_mode("eco"))

    clock(SPACING - 1)
    assert entity.coordinator.command_slot(SERIAL) == START + SPACING
    clock(SPACING)
    assert entity.coordinator.command_slot(SERIAL) is None


def test_a_command_at_exactly_the_spacing_goes_out_and_opens_the_next_event(integration, ha, clock):
    entity, cloud = make(integration)
    run(entity.async_set_operation_mode("eco"))

    clock(SPACING)
    run(entity.async_set_operation_mode("auto"))

    assert sent(cloud) == ["POST /eco", "POST /auto"]
    assert entity.coordinator._event_start == {SERIAL: START + SPACING}


# ------------------------------------------------------------------ holding back


def test_a_command_after_the_group_window_is_held_not_refused(integration, ha, clock):
    entity, cloud = make(integration)
    run(entity.async_set_operation_mode("eco"))
    clock(300)

    run(entity.async_set_operation_mode("auto"))  # no exception

    assert sent(cloud) == ["POST /eco"]
    attrs = entity.extra_state_attributes
    assert attrs["deferred_commands"] == ["mode"]
    assert attrs["deferred_until"] == "2027-01-15T08:30:00+00:00"  # START + 1800
    assert deferred_timer(ha)["delay"] == SPACING - 300


def test_the_held_command_is_shown_as_if_sent(integration, ha, clock):
    entity, cloud = make(integration)
    run(entity.async_set_operation_mode("eco"))
    clock(300)

    run(entity.async_set_operation_mode("auto"))
    assert entity.current_operation == "auto"

    # a regular poll that still reports the old mode must not flip the display back
    reading = {SERIAL: {"Cmd": "3", "T_SetPoint": "55"}}
    entity.coordinator._hold_commanded(reading, set())
    assert reading[SERIAL]["Cmd"] == "17"


def test_the_held_command_is_sent_when_the_spacing_ends_and_only_once(integration, ha, clock):
    entity, cloud = make(integration)
    run(entity.async_set_operation_mode("eco"))
    clock(300)
    run(entity.async_set_operation_mode("auto"))
    timer = deferred_timer(ha)

    clock(SPACING)
    run(timer["action"](None))
    run(timer["action"](None))  # a second firing finds nothing

    assert sent(cloud) == ["POST /eco", "POST /auto"]
    assert entity.coordinator.deferred_state(SERIAL) == ([], None)
    assert entity.coordinator._event_start == {SERIAL: START + SPACING}  # the batch opened a new event


def test_latest_wins_per_kind(integration, ha, clock):
    entity, cloud = make(integration)
    run(entity.async_set_operation_mode("eco"))
    clock(300)
    run(entity.async_set_operation_mode("auto"))
    clock(400)
    run(entity.async_set_operation_mode("off"))

    assert entity.coordinator.deferred_state(SERIAL)[0] == ["mode"]
    assert len([t for t in ha.timers if t["delay"] > 100 and not t["cancelled"]]) == 1
    clock(SPACING)
    run(deferred_timer(ha)["action"](None))

    assert sent(cloud) == ["POST /eco", "POST /off"]


def test_different_kinds_are_kept_side_by_side_and_go_out_as_one_group(integration, ha, clock):
    entity, cloud = make(integration)
    run(entity.async_set_operation_mode("manual"))
    clock(300)
    run(entity.async_set_operation_mode("auto"))
    run(entity.async_set_holiday("2026-12-24"))
    assert entity.coordinator.deferred_state(SERIAL)[0] == ["mode", "holiday"]

    clock(SPACING)
    run(deferred_timer(ha)["action"](None))

    assert sent(cloud) == ["POST /manual", "POST /auto", "POST /holiday"]
    clock(SPACING + 10)  # the batch was one event: a command ten seconds later is in its group
    run(entity.async_set_operation_mode("eco"))
    assert sent(cloud)[-1] == "POST /eco"


def test_a_setpoint_held_in_manual_mode_is_replaced_by_a_later_one(integration, ha, clock):
    entity, cloud = make(integration)
    run(entity.async_set_operation_mode("manual"))
    clock(300)
    run(entity.async_set_temperature(temperature=60))
    run(entity.async_set_temperature(temperature=62))
    assert entity.native_target_temperature == 62
    clock(SPACING)

    run(deferred_timer(ha)["action"](None))

    temperatures = [r.json for r in cloud.requests if r.path == "/manual"]
    assert temperatures == [{"T_SetPoint": 55}, {"T_SetPoint": 62}]


def test_a_command_joins_the_held_ones_even_when_the_spacing_has_just_ended(integration, ha, clock):
    entity, cloud = make(integration)
    run(entity.async_set_operation_mode("eco"))
    clock(300)
    run(entity.async_set_operation_mode("auto"))
    clock(SPACING + 1)  # the timer has not run yet

    run(entity.async_set_operation_mode("eco"))

    assert sent(cloud) == ["POST /eco"]
    assert entity.coordinator.deferred_state(SERIAL)[0] == ["mode"]
    run(deferred_timer(ha)["action"](None))
    assert sent(cloud) == ["POST /eco", "POST /eco"]


def test_held_commands_are_dropped_on_shutdown_and_never_sent(integration, ha, clock):
    entity, cloud = make(integration)
    run(entity.async_set_operation_mode("eco"))
    clock(300)
    run(entity.async_set_operation_mode("auto"))
    timer = deferred_timer(ha)

    run(entity.coordinator.async_shutdown())
    clock(SPACING)
    run(timer["action"](None))  # even if the timer still fired

    assert timer["cancelled"] is True
    assert entity.coordinator.deferred_state(SERIAL) == ([], None)
    assert sent(cloud) == ["POST /eco"]


def test_nothing_is_held_once_shutdown_has_started(integration, ha, clock):
    entity, cloud = make(integration)
    run(entity.async_set_operation_mode("eco"))
    clock(300)
    run(entity.coordinator.async_shutdown())

    run(entity.async_set_operation_mode("auto"))

    assert [t for t in ha.timers if t["delay"] > 100] == []


@pytest.mark.parametrize("filled", [231, 260])
def test_the_quota_guard_still_applies_when_the_held_command_goes_out(integration, ha, clock, caplog, filled):
    entity, cloud = make(integration, quota_warn=200, quota_soft=230, quota_hard=250)
    run(entity.async_set_operation_mode("eco"))
    clock(300)
    run(entity.async_set_operation_mode("auto"))
    run(entity.async_set_holiday("2026-12-24"))  # not auto/off: refused at the soft lock when it is due
    fill(entity.coordinator.client, filled, age=0.0)
    clock(SPACING)

    with caplog.at_level(logging.WARNING):
        run(deferred_timer(ha)["action"](None))

    posts = sent(cloud)
    assert "POST /holiday" not in posts
    assert any("dropped and not sent" in r.getMessage() and "holiday" in r.getMessage() for r in caplog.records)
    assert ("POST /auto" in posts) == (filled < 250)  # auto still goes through the soft lock, not the hard one


def test_a_dropped_batch_gives_the_spacing_back(integration, ha, clock):
    entity, cloud = make(integration, quota_warn=200, quota_soft=230, quota_hard=250)
    run(entity.async_set_operation_mode("eco"))
    clock(300)
    run(entity.async_set_holiday("2026-12-24"))
    fill(entity.coordinator.client, 255, age=0.0)
    clock(SPACING)

    run(deferred_timer(ha)["action"](None))

    assert entity.coordinator._event_start == {SERIAL: START}  # nothing went out: the old event stays


def test_held_commands_are_dropped_if_the_cloud_started_refusing(integration, ha, clock):
    entity, cloud = make(integration)
    run(entity.async_set_operation_mode("eco"))
    clock(300)
    run(entity.async_set_operation_mode("auto"))
    entity.coordinator.rate_limited = True
    clock(SPACING)

    run(deferred_timer(ha)["action"](None))

    assert sent(cloud) == ["POST /eco"]


def test_the_guard_still_refuses_at_request_time(integration, ha, clock):
    entity, cloud = make(integration)
    run(entity.async_set_operation_mode("eco"))
    clock(300)
    fill(entity.coordinator.client, 395, age=0.0)

    with pytest.raises(Exception, match="soft limit"):
        run(entity.async_set_holiday("2026-12-24"))

    assert entity.coordinator.deferred_state(SERIAL) == ([], None)


# ------------------------------------------------------------------ failures and the schedule


def test_a_rejected_first_command_does_not_open_an_event(integration, ha, clock):
    from test_api_refresh import Reply

    entity, cloud = make(integration, routes({("POST", "/eco"): [Reply(404)]}))

    with pytest.raises(Exception):
        run(entity.async_set_operation_mode("eco"))

    assert entity.coordinator._event_start == {}
    clock(300)
    assert entity.coordinator.command_slot(SERIAL) is None


def test_a_schedule_write_inside_the_spacing_is_refused_with_the_time_it_is_allowed(integration, ha, clock):
    entity, cloud = make(integration)
    run(entity.async_set_operation_mode("eco"))
    clock(300)
    before = len(cloud.requests)

    with pytest.raises(Exception, match=r"changed again from \d\d:\d\d\. Nothing was written"):
        run(entity.async_set_schedule(monday="06:00-08:00"))

    assert len(cloud.requests) == before  # not even the read
    assert entity.coordinator.deferred_state(SERIAL) == ([], None)


def test_the_refusal_names_the_end_of_the_spacing_in_local_time(integration, ha, clock):
    entity, cloud = make(integration)
    run(entity.async_set_operation_mode("eco"))
    clock(300)

    with pytest.raises(Exception) as caught:
        run(entity.async_set_schedule(monday="06:00-08:00"))

    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo

    expected = datetime.fromtimestamp(START + SPACING, timezone.utc).astimezone(ZoneInfo("Europe/Nicosia"))
    assert expected.strftime("%H:%M") in str(caught.value)


def test_a_schedule_write_in_the_group_window_goes_out_with_the_mode_change(integration, ha, clock):
    entity, cloud = make(integration)
    run(entity.async_set_operation_mode("eco"))
    clock(5)

    run(entity.async_set_schedule(monday="06:00-08:00"))

    assert "POST /auto/raw-temperatures" in sent(cloud)


def test_a_schedule_write_opens_an_event_and_a_later_command_is_held(integration, ha, clock):
    entity, cloud = make(integration)

    run(entity.async_set_schedule(monday="06:00-08:00"))
    clock(300)
    run(entity.async_set_operation_mode("eco"))

    assert entity.coordinator._event_start == {SERIAL: START}
    assert "POST /eco" not in sent(cloud)
    assert entity.coordinator.deferred_state(SERIAL)[0] == ["mode"]


def test_a_schedule_write_that_wrote_nothing_does_not_open_an_event(integration, ha, clock):
    entity, cloud = make(integration)

    run(entity.async_set_schedule(monday="06:00-10:00, 18:00-24:00"))  # the plan already has this

    assert entity.coordinator._event_start == {}


# ------------------------------------------------------------------ persistence


def test_the_event_start_is_saved_with_the_request_log_and_restored(integration, ha, clock):
    entity, cloud = make(integration)
    run(entity.async_set_operation_mode("eco"))
    saved = json.loads(json.dumps(entity.coordinator.export_state()))
    assert saved["command_events"] == {SERIAL: START}

    clock(300)
    fresh, fresh_cloud = make(integration)
    fresh.coordinator.restore_state(saved)

    run(fresh.async_set_operation_mode("auto"))  # held: a restart does not reset the spacing
    assert sent(fresh_cloud) == []
    assert fresh.coordinator.deferred_state(SERIAL)[0] == ["mode"]


def test_an_event_older_than_the_spacing_is_not_restored(integration, ha, clock):
    entity, _ = make(integration)

    clock(SPACING + 1)
    entity.coordinator.restore_state({"command_events": {SERIAL: START}})

    assert entity.coordinator._event_start == {}


@pytest.mark.parametrize("junk", [None, [], {"command_events": []}, {"command_events": {SERIAL: "x"}},
                                  {"command_events": {SERIAL: True}}, {"command_events": {"other": START}},
                                  {"command_events": {SERIAL: float("nan")}}])
def test_damaged_saved_events_are_ignored(integration, ha, clock, junk):
    entity, _ = make(integration)

    entity.coordinator.restore_state(junk)

    assert entity.coordinator._event_start == {}


def test_an_event_from_the_future_counts_from_now(integration, ha, clock):
    entity, _ = make(integration)

    entity.coordinator.restore_state({"command_events": {SERIAL: START + 99999}})

    assert entity.coordinator._event_start == {SERIAL: START}


# ------------------------------------------------------------------ the spacing option


def spacing(integration, **options):
    coordinator, _ = build(integration, routes(), options=options or None)
    return coordinator.command_spacing


def test_the_spacing_defaults_to_30_minutes_without_the_option(integration, ha, const):
    assert const.COMMAND_SPACING_SECONDS == 1800 and const.COMMAND_GROUP_SECONDS == 120
    assert (const.MIN_COMMAND_SPACING_MINUTES, const.MAX_COMMAND_SPACING_MINUTES) == (10, 60)
    assert spacing(integration) == 1800


@pytest.mark.parametrize(("saved", "seconds"), [(10, 600), (45, 2700), (60, 3600), (9, 600), (1, 600),
                                               (61, 3600), (500, 3600), ("20", 1200), (20.0, 1200),
                                               ("x", 1800), (None, 1800)])
def test_the_saved_spacing_is_clamped_to_10_to_60_minutes(integration, ha, saved, seconds):
    assert spacing(integration, command_spacing_minutes=saved) == seconds


def test_a_changed_option_applies_to_the_next_command(integration, ha, clock):
    entity, cloud = make(integration, command_spacing_minutes=10)
    run(entity.async_set_operation_mode("eco"))

    clock(300)
    run(entity.async_set_operation_mode("auto"))
    assert entity.extra_state_attributes["deferred_until"] == "2027-01-15T08:10:00+00:00"  # START + 600
    assert deferred_timer(ha)["delay"] == 300

    entity.coordinator.config_entry.options["command_spacing_minutes"] = 60
    entity.coordinator._deferred.clear()
    assert entity.coordinator.command_slot(SERIAL) == START + 3600


def test_a_ten_minute_spacing_lets_a_command_through_after_ten_minutes(integration, ha, clock):
    entity, cloud = make(integration, command_spacing_minutes=10)
    run(entity.async_set_operation_mode("eco"))

    clock(601)
    run(entity.async_set_operation_mode("auto"))

    assert sent(cloud) == ["POST /eco", "POST /auto"]


def test_the_options_form_offers_the_spacing_between_10_and_60(config_flow):
    import voluptuous as vol
    from test_holiday import good, options_flow

    schema = run(options_flow(config_flow).async_step_init(None))["data_schema"]

    assert schema(good())["command_spacing_minutes"] == 30
    for ok_minutes in (10, 60):
        assert schema(good(command_spacing_minutes=ok_minutes))["command_spacing_minutes"] == ok_minutes
    for bad in (9, 61, 0, -5):
        with pytest.raises(vol.Invalid):
            schema(good(command_spacing_minutes=bad))


def test_the_spacing_option_is_translated():
    options = json.loads((PKG_DIR / "translations" / "en.json").read_text())["options"]["step"]["init"]

    assert options["data"]["command_spacing_minutes"]
    assert "10-60" in options["data_description"]["command_spacing_minutes"]
