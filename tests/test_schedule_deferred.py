"""set_schedule inside the command spacing is held back and written when the spacing ends (P42)."""
from __future__ import annotations

import asyncio
import logging
import time

import pytest

from conftest import PKG_DIR  # noqa: F401  (keeps the fixture import order of the sibling tests)
from helpers_schedule import REAL_PLAN, SERIAL, Cloud, day, heater, ok, plan_with
from test_api_refresh import Reply

START = 1_800_000_000.0
SPACING = 1800
STATUS = {"T_Avg": "50", "Cmd": "17", "T_SetPoint": "55", "T_set_min": "20", "T_set_max": "70"}
RAW = ("POST", "/auto/raw-temperatures")


def run(coroutine):
    return asyncio.run(coroutine)


def routes(more=None):
    base = {(m, p): [ok()] for m, p in (
        ("POST", "/manual"), ("POST", "/auto"), ("POST", "/eco"), ("POST", "/off"), ("POST", "/holiday"),
    )}
    base[("GET", "/auto/raw-temperatures")] = [ok(REAL_PLAN)]
    base[RAW] = [ok()]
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


def make(integration, cloud=None, *, read_plan=False, **options):
    entity, cloud = heater(integration, cloud or routes(), options=options or None, status=dict(STATUS))
    if read_plan:
        run(entity.coordinator.async_read_schedule(SERIAL))
    return entity, cloud


def sent(cloud):
    return [p for p in cloud.paths if p.startswith("POST")]


def deferred_timer(ha):
    return next(t for t in ha.timers if t["delay"] > 100 and not t["cancelled"])


def open_event(entity, clock, at=300):
    """A mode change opens the event, then the clock moves past the group window."""
    run(entity.async_set_operation_mode("eco"))
    clock(at)


def written_plan(cloud):
    raw = [r for r in cloud.requests if r.method == "POST" and r.path == "/auto/raw-temperatures"]
    assert len(raw) == 1, f"expected one plan write, saw {len(raw)}"
    return raw[0].json


def fire(ha, clock, at=SPACING):
    clock(at)
    run(deferred_timer(ha)["action"](None))


# ------------------------------------------------------------------ holding back


def test_set_schedule_inside_the_spacing_is_held_not_refused(integration, ha, clock):
    entity, cloud = make(integration)
    open_event(entity, clock)
    before = len(cloud.requests)

    run(entity.async_set_schedule(monday="06:00-08:00"))  # no exception

    assert len(cloud.requests) == before  # not even the read: nothing leaves before the spacing ends
    attrs = entity.extra_state_attributes
    assert attrs["deferred_commands"] == ["schedule"]
    assert attrs["deferred_until"] == "2027-01-15T08:30:00+00:00"  # START + 1800
    assert deferred_timer(ha)["delay"] == SPACING - 300


def test_a_second_call_keeps_the_hold_time_and_the_single_timer(integration, ha, clock):
    entity, cloud = make(integration)
    open_event(entity, clock)
    run(entity.async_set_schedule(monday="06:00-08:00"))
    clock(900)

    run(entity.async_set_schedule(tuesday="06:00-08:00"))

    attrs = entity.extra_state_attributes
    assert attrs["deferred_commands"] == ["schedule"]  # one entry, merged
    assert attrs["deferred_until"] == "2027-01-15T08:30:00+00:00"
    assert len([t for t in ha.timers if t["delay"] > 100 and not t["cancelled"]]) == 1


def test_the_held_plan_is_written_once_when_the_spacing_ends(integration, ha, clock):
    entity, cloud = make(integration)
    open_event(entity, clock)
    run(entity.async_set_schedule(monday="06:00-08:00"))

    fire(ha, clock)

    payload = written_plan(cloud)
    assert payload["DayPrg_0"] == day({6: 60, 7: 60})
    assert payload["DayPrg_1"] == REAL_PLAN["DayPrg_1"]  # days not given stay as read
    assert payload["Time_prg"] != "0"  # days given: the local minute of the week, like a direct write
    assert entity.coordinator.deferred_state(SERIAL) == ([], None)
    assert entity.coordinator._event_start == {SERIAL: START + SPACING}  # the batch opened a new event
    assert "POST /tcomfort" not in sent(cloud)


def test_a_second_firing_finds_nothing_and_writes_nothing(integration, ha, clock):
    entity, cloud = make(integration)
    open_event(entity, clock)
    run(entity.async_set_schedule(monday="06:00-08:00"))
    timer = deferred_timer(ha)
    clock(SPACING)

    run(timer["action"](None))
    run(timer["action"](None))

    written_plan(cloud)  # exactly one


# ------------------------------------------------------------------ merging


def test_later_calls_win_per_weekday_and_the_other_days_stay(integration, ha, clock):
    entity, cloud = make(integration)
    open_event(entity, clock)
    run(entity.async_set_schedule(monday="06:00-08:00"))
    run(entity.async_set_schedule(tuesday="07:00-09:00"))
    run(entity.async_set_schedule(monday="10:00-12:00"))  # replaces the first monday

    fire(ha, clock)

    payload = written_plan(cloud)
    assert payload["DayPrg_0"] == day({10: 60, 11: 60})
    assert payload["DayPrg_1"] == day({7: 60, 8: 60})
    for index in (2, 3, 4, 5, 6):
        assert payload[f"DayPrg_{index}"] == REAL_PLAN[f"DayPrg_{index}"]
    assert len([r for r in cloud.requests if r.method == "GET"]) == 1  # one read for all held calls


def test_a_cleared_day_in_a_later_call_wins_over_windows_held_before(integration, ha, clock):
    entity, cloud = make(integration)
    open_event(entity, clock)
    run(entity.async_set_schedule(monday="06:00-08:00"))
    run(entity.async_set_schedule(monday="none"))

    fire(ha, clock)

    assert written_plan(cloud)["DayPrg_0"] == day({})


def test_window_temperature_belongs_to_the_days_of_its_own_call(integration, ha, clock):
    entity, cloud = make(integration)
    open_event(entity, clock)
    run(entity.async_set_schedule(monday="06:00-08:00", window_temperature=50))
    run(entity.async_set_schedule(tuesday="06:00-08:00"))  # no window_temperature: the plan's own level (60)

    fire(ha, clock)

    payload = written_plan(cloud)
    assert payload["DayPrg_0"] == day({6: 50, 7: 50})
    assert payload["DayPrg_1"] == day({6: 60, 7: 60})


def test_the_last_tcomfort_wins_and_goes_out_once(integration, ha, clock):
    entity, cloud = make(integration)
    open_event(entity, clock)
    run(entity.async_set_schedule(tcomfort=40))
    run(entity.async_set_schedule(tcomfort=45))

    fire(ha, clock)

    holds = [r.json for r in cloud.requests if r.path == "/tcomfort"]
    assert len(holds) == 1 and 45 in holds[0].values()
    payload = written_plan(cloud)
    assert payload["DayPrg_0"] == day({h: 60 for h in (6, 7, 8, 9, 18, 19, 20, 21, 22, 23)}, base=45)
    assert payload["Time_prg"] == "0"  # tcomfort alone, as the app saves it


def test_a_later_call_without_tcomfort_does_not_cancel_a_held_tcomfort(integration, ha, clock):
    entity, cloud = make(integration)
    open_event(entity, clock)
    run(entity.async_set_schedule(tcomfort=40))
    run(entity.async_set_schedule(monday="06:00-08:00"))

    fire(ha, clock)

    holds = [r.json for r in cloud.requests if r.path == "/tcomfort"]
    assert len(holds) == 1 and 40 in holds[0].values()
    payload = written_plan(cloud)
    assert payload["DayPrg_0"] == day({6: 60, 7: 60}, base=40)
    assert payload["Time_prg"] != "0"  # a day was given: not the tcomfort-only form


def test_the_plan_is_built_on_the_plan_read_when_the_spacing_ends(integration, ha, clock):
    app_edit = plan_with(DayPrg_2=day({5: 60}))
    entity, cloud = make(integration, routes({("GET", "/auto/raw-temperatures"): [ok(app_edit)]}))
    open_event(entity, clock)
    run(entity.async_set_schedule(monday="06:00-08:00"))

    fire(ha, clock)

    payload = written_plan(cloud)
    assert payload["DayPrg_2"] == day({5: 60})  # the day the app changed meanwhile is kept
    assert payload["DayPrg_0"] == day({6: 60, 7: 60})


def test_a_plan_read_earlier_does_not_replace_the_plan_read_when_the_spacing_ends(integration, ha, clock):
    app_edit = plan_with(DayPrg_2=day({5: 60}))
    cloud = routes({("GET", "/auto/raw-temperatures"): [ok(REAL_PLAN), ok(app_edit)]})
    entity, cloud = make(integration, cloud, read_plan=True)  # the first read shows the plan as it was
    open_event(entity, clock)
    run(entity.async_set_schedule(monday="06:00-08:00"))

    fire(ha, clock)

    assert written_plan(cloud)["DayPrg_2"] == day({5: 60})


# ------------------------------------------------------------------ validation stays immediate


def test_a_bad_window_is_refused_at_the_call_and_nothing_is_held(integration, ha, clock):
    entity, cloud = make(integration)
    open_event(entity, clock)

    with pytest.raises(Exception, match="whole hours|hour"):
        run(entity.async_set_schedule(monday="06:30-08:00"))

    assert entity.coordinator.deferred_state(SERIAL) == ([], None)


def test_out_of_range_temperatures_and_an_empty_call_are_refused_at_the_call(integration, ha, clock):
    entity, cloud = make(integration)
    open_event(entity, clock)

    for kwargs in ({"monday": "06:00-08:00", "window_temperature": 99}, {"tcomfort": 10}, {}):
        with pytest.raises(Exception):
            run(entity.async_set_schedule(**kwargs))

    assert entity.coordinator.deferred_state(SERIAL) == ([], None)


def test_tcomfort_at_the_heating_level_is_refused_at_the_call(integration, ha, clock):
    entity, cloud = make(integration, read_plan=True)
    open_event(entity, clock)

    with pytest.raises(Exception, match="must stay below the plan's heating level"):
        run(entity.async_set_schedule(tcomfort=65))

    assert entity.coordinator.deferred_state(SERIAL) == ([], None)


def test_window_temperature_without_use_is_refused_at_the_call(integration, ha, clock):
    entity, cloud = make(integration, read_plan=True)
    open_event(entity, clock)

    with pytest.raises(Exception, match="changes nothing here"):
        run(entity.async_set_schedule(tcomfort=40, window_temperature=50))

    assert entity.coordinator.deferred_state(SERIAL) == ([], None)


def test_a_call_is_checked_against_the_calls_already_held(integration, ha, clock):
    entity, cloud = make(integration, read_plan=True)
    open_event(entity, clock)
    run(entity.async_set_schedule(tcomfort=45))  # fine on its own

    with pytest.raises(Exception, match="must be above the hold temperature"):
        run(entity.async_set_schedule(monday="06:00-08:00", window_temperature=40))  # fine against 30, not against 45

    # the refused call did not disturb what was held
    fire(ha, clock)
    holds = [r.json for r in cloud.requests if r.path == "/tcomfort"]
    assert len(holds) == 1 and 45 in holds[0].values()


def test_a_refused_call_does_not_replace_the_held_ones(integration, ha, clock):
    entity, cloud = make(integration, read_plan=True)
    open_event(entity, clock)
    run(entity.async_set_schedule(monday="06:00-08:00"))

    with pytest.raises(Exception):
        run(entity.async_set_schedule(tcomfort=65))

    fire(ha, clock)
    assert written_plan(cloud)["DayPrg_0"] == day({6: 60, 7: 60})


@pytest.mark.parametrize("filled", [231, 260])
def test_the_quota_guard_refuses_at_the_call(integration, ha, clock, filled):
    entity, cloud = make(integration, quota_warn=200, quota_soft=230, quota_hard=250)
    open_event(entity, clock)
    from helpers_schedule import fill

    fill(entity.coordinator.client, filled, age=0.0)

    with pytest.raises(Exception):
        run(entity.async_set_schedule(monday="06:00-08:00"))

    assert entity.coordinator.deferred_state(SERIAL) == ([], None)


def test_a_call_that_would_not_fit_below_the_soft_lock_is_refused_at_the_call(integration, ha, clock):
    entity, cloud = make(integration, quota_warn=200, quota_soft=230, quota_hard=250)
    open_event(entity, clock)
    from helpers_schedule import fill

    fill(entity.coordinator.client, 228, age=0.0)  # below the soft lock, but not 3 requests below it

    with pytest.raises(Exception, match="soft limit"):
        run(entity.async_set_schedule(tcomfort=40))

    assert entity.coordinator.deferred_state(SERIAL) == ([], None)


def test_a_rate_limited_account_refuses_at_the_call(integration, ha, clock):
    entity, cloud = make(integration)
    open_event(entity, clock)
    entity.coordinator.rate_limited = True

    with pytest.raises(Exception, match="rate limiting"):
        run(entity.async_set_schedule(monday="06:00-08:00"))

    assert entity.coordinator.deferred_state(SERIAL) == ([], None)


def test_the_plain_write_still_refuses_if_an_event_opened_while_it_waited(integration, ha, clock):
    entity, cloud = make(integration)
    open_event(entity, clock)

    with pytest.raises(Exception, match=r"changed again from \d\d:\d\d\. Nothing was written"):
        run(entity.coordinator.async_write_plan(SERIAL, lambda plan: plan))


# ------------------------------------------------------------------ order with the other held commands


def test_the_batch_keeps_the_order_of_the_latest_call_of_each_kind(integration, ha, clock):
    entity, cloud = make(integration)
    open_event(entity, clock)
    run(entity.async_set_schedule(monday="06:00-08:00"))
    run(entity.async_set_operation_mode("auto"))
    run(entity.async_set_schedule(tuesday="06:00-08:00"))  # the schedule moves behind the mode

    assert entity.coordinator.deferred_state(SERIAL)[0] == ["mode", "schedule"]
    fire(ha, clock)

    posts = sent(cloud)
    assert posts.index("POST /auto") < posts.index("POST /auto/raw-temperatures")
    payload = written_plan(cloud)
    assert payload["DayPrg_0"] == day({6: 60, 7: 60}) and payload["DayPrg_1"] == day({6: 60, 7: 60})


def test_a_mode_held_after_the_schedule_goes_out_after_it(integration, ha, clock):
    entity, cloud = make(integration)
    open_event(entity, clock)
    run(entity.async_set_schedule(monday="06:00-08:00"))
    run(entity.async_set_operation_mode("auto"))
    assert entity.coordinator.deferred_state(SERIAL)[0] == ["schedule", "mode"]

    fire(ha, clock)

    posts = sent(cloud)
    assert posts.index("POST /auto/raw-temperatures") < posts.index("POST /auto")


def test_a_call_while_the_batch_is_being_sent_queues_behind_it(integration, ha, clock):
    entity, cloud = make(integration)
    open_event(entity, clock)
    entity.coordinator._firing.add(SERIAL)

    run(entity.async_set_schedule(monday="06:00-08:00"))

    assert entity.coordinator.deferred_state(SERIAL)[0] == ["schedule"]
    assert [t for t in ha.timers if t["delay"] > 100 and not t["cancelled"]] == []  # the running batch picks it up


# ------------------------------------------------------------------ the confirm read


def test_the_deferred_write_is_confirmed_by_the_same_read_back_as_a_direct_one(integration, ha, clock):
    new = plan_with(DayPrg_0=day({6: 60, 7: 60}))
    entity, cloud = make(integration, routes({("GET", "/auto/raw-temperatures"): [ok(REAL_PLAN), ok(new)]}))
    coordinator = entity.coordinator
    open_event(entity, clock)
    run(entity.async_set_schedule(monday="06:00-08:00"))

    fire(ha, clock)

    state = coordinator.schedules[SERIAL]
    assert state.written is not None and state.confirmed is False  # sent, not yet seen back
    assert state.plan.days[0] == tuple(int(day({6: 60, 7: 60})[i:i + 2]) for i in range(0, 48, 2))
    confirm = [t for t in ha.timers if t["delay"] == 20 and not t["cancelled"]][-1]  # the plan's, after the mode's
    reads = len([r for r in cloud.requests if r.method == "GET"])

    run(confirm["action"](None))

    assert len([r for r in cloud.requests if r.method == "GET"]) == reads + 1  # the 20 second read
    assert (state.confirmed, state.written, state.mismatch) == (True, None, False)


def test_a_deferred_write_does_not_start_a_status_confirm_poll(integration, ha, clock):
    entity, cloud = make(integration)
    open_event(entity, clock)
    run(entity.async_set_schedule(monday="06:00-08:00"))
    pending = entity.coordinator._pending[SERIAL]  # the eco from the first command

    fire(ha, clock)

    assert entity.coordinator._pending[SERIAL] is pending  # a plan write has no commanded mode to confirm
    assert not any(r.path == "/status" for r in cloud.requests)


def test_a_mode_change_in_the_same_batch_still_gets_its_status_confirm(integration, ha, clock):
    entity, cloud = make(integration)
    open_event(entity, clock)
    run(entity.async_set_schedule(monday="06:00-08:00"))
    run(entity.async_set_operation_mode("auto"))
    pending = entity.coordinator._pending[SERIAL]  # the eco from the first command

    fire(ha, clock)

    assert entity.coordinator._pending[SERIAL] is not pending  # replaced: the held mode is confirmed by a status poll


# ------------------------------------------------------------------ failures are visible


def test_a_rejected_plan_write_is_logged_and_shown_and_gives_the_spacing_back(integration, ha, clock, caplog):
    entity, cloud = make(integration, routes({RAW: [Reply(404)]}))
    open_event(entity, clock)
    run(entity.async_set_schedule(monday="06:00-08:00"))

    with caplog.at_level(logging.WARNING):
        fire(ha, clock)

    assert any("dropped and not sent" in r.getMessage() and "schedule" in r.getMessage() for r in caplog.records)
    assert any("command_dropped" in str(key) for key in ha.issues)  # the Repairs notice
    assert entity.coordinator.deferred_state(SERIAL) == ([], None)
    assert entity.coordinator._event_start == {SERIAL: START}  # nothing went out: the old event stays
    assert entity.coordinator.schedules[SERIAL].written is None


def test_a_failure_that_may_have_reached_the_heater_keeps_the_event_open(integration, ha, clock, caplog):
    entity, cloud = make(integration, routes({RAW: [Reply(500)]}))
    open_event(entity, clock)
    run(entity.async_set_schedule(monday="06:00-08:00"))

    with caplog.at_level(logging.WARNING):
        fire(ha, clock)

    assert any("dropped and not sent" in r.getMessage() for r in caplog.records)
    assert entity.coordinator._event_start == {SERIAL: START + SPACING}  # unclear: it may have switched


def test_a_plan_that_is_refused_only_against_the_fresh_plan_is_dropped_and_shown(integration, ha, clock, caplog):
    entity, cloud = make(integration)  # plan never read: the call cannot be checked yet
    open_event(entity, clock)
    run(entity.async_set_schedule(tcomfort=65))  # held

    with caplog.at_level(logging.WARNING):
        fire(ha, clock)

    assert any("dropped and not sent" in r.getMessage() and "heating level" in r.getMessage() for r in caplog.records)
    assert sent(cloud) == ["POST /eco"]  # not written
    assert any("command_dropped" in str(key) for key in ha.issues)
    assert entity.coordinator._event_start == {SERIAL: START}


def test_the_quota_guard_applies_again_when_the_held_plan_goes_out(integration, ha, clock, caplog):
    entity, cloud = make(integration, quota_warn=200, quota_soft=230, quota_hard=250)
    open_event(entity, clock)
    run(entity.async_set_schedule(monday="06:00-08:00"))
    from helpers_schedule import fill

    fill(entity.coordinator.client, 255, age=0.0)

    with caplog.at_level(logging.WARNING):
        fire(ha, clock)

    assert sent(cloud) == ["POST /eco"]
    assert any("dropped and not sent" in r.getMessage() for r in caplog.records)
    assert entity.coordinator._event_start == {SERIAL: START}


def test_a_held_plan_is_dropped_on_shutdown_and_never_sent(integration, ha, clock):
    entity, cloud = make(integration)
    open_event(entity, clock)
    run(entity.async_set_schedule(monday="06:00-08:00"))
    timer = deferred_timer(ha)

    run(entity.coordinator.async_shutdown())
    clock(SPACING)
    run(timer["action"](None))

    assert timer["cancelled"] is True
    assert entity.coordinator.deferred_state(SERIAL) == ([], None)
    assert sent(cloud) == ["POST /eco"]


def test_a_plan_that_needs_no_change_when_it_is_due_writes_nothing_and_gives_the_spacing_back(integration, ha, clock):
    entity, cloud = make(integration)
    open_event(entity, clock)
    run(entity.async_set_schedule(monday="06:00-10:00, 18:00-24:00"))  # what the plan already has

    fire(ha, clock)

    assert "POST /auto/raw-temperatures" not in sent(cloud)
    assert entity.coordinator._event_start == {SERIAL: START}
    assert entity.coordinator.schedules[SERIAL].written is None
