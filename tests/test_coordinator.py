"""Coordinator behaviour: daily limit, quota locks, delayed mode confirmation, offline heater."""
from __future__ import annotations

import asyncio
from datetime import timedelta
import time
from types import SimpleNamespace

import pytest

from conftest import _Store, load_full
from test_api_refresh import Reply, Session, client_with

DAY = 86400
SERIAL = "S1"
DEVICES = [{"seriale": SERIAL, "nome": "Heater", "type": "TMEC"}]
DAILY = Reply(200, {"success": False, "error": "Daily request limit exceeded"})
OFFLINE = Reply(200, {"success": False, "error": "Water heater not found, check the Wi-Fi connection"})


def reading(cmd="17", **more):
    return Reply(200, {"result": {"T_Avg": "50", "Cmd": cmd, "T_SetPoint": "55", **more}})


def _update_entry(entry, data):
    entry.data = data


class Hass:
    loop = SimpleNamespace(call_soon_threadsafe=lambda func, *args: func(*args))
    config_entries = SimpleNamespace(async_update_entry=_update_entry)

    async def async_add_executor_job(self, func, *args):
        return func(*args)


# These tests were written against the old defaults (370 / 390 / 400); the new
# defaults (200 / 230 / 250) are tested in test_app_reserve.py.
LEGACY_QUOTA = {"quota_warn": 370, "quota_soft": 390, "quota_hard": 400}


class Entry:
    entry_id = "E1"

    def __init__(self, options=None) -> None:
        self.options = {**LEGACY_QUOTA, **(options or {})}
        self.data = {}


def build(integration, ha, *, status=(), options=None, devices=DEVICES):
    session = Session(status=list(status))
    client = client_with(load_full("api"), session)
    store = _Store(None, 1, "key")
    coordinator = integration.ThermowattCoordinator(Hass(), Entry(options), client, devices, store)
    return coordinator, client, session, store


def poll(coordinator):
    asyncio.run(coordinator.async_refresh())


def fill(client, count, age=10.0):
    now = time.time()
    client._sent.clear()
    client._sent.extend((now - age - i * 0.001, "status") for i in range(count))


# ------------------------------------------------------------------ daily limit reply


def test_a_daily_limit_reply_in_a_200_body_pauses_polling_for_an_hour(integration, ha):
    coordinator, client, session, store = build(integration, ha, status=[DAILY])

    poll(coordinator)

    assert coordinator.rate_limited is True
    assert coordinator.last_update_success is False
    assert coordinator.update_interval == timedelta(seconds=3600)
    issue = ha.issues["rate_limited_E1"]
    assert issue["translation_key"] == "rate_limited"
    assert issue["translation_placeholders"]["retry"] == "hourly"


def test_http_429_also_marks_the_account_rate_limited_and_raises_the_issue(integration, ha):
    coordinator, client, session, store = build(integration, ha, status=[Reply(429)])

    poll(coordinator)

    assert coordinator.rate_limited is True
    assert "rate_limited_E1" in ha.issues
    assert coordinator.update_interval > coordinator.base_interval


def test_the_account_recovers_with_the_next_good_poll(integration, ha, monkeypatch):
    coordinator, client, session, store = build(integration, ha, status=[DAILY, reading()])

    poll(coordinator)
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + 3700)  # the poll the backoff scheduled
    poll(coordinator)

    assert coordinator.rate_limited is False
    assert ha.issues == {}
    assert coordinator.update_interval == coordinator.base_interval
    assert coordinator.last_update_success is True


# ------------------------------------------------------------------ quota levels and Repairs


def test_quota_level_follows_the_request_count(integration, ha):
    coordinator, client, session, store = build(integration, ha)
    for count, level in [(100, "ok"), (370, "warn"), (390, "soft"), (400, "hard")]:
        fill(client, count)
        assert coordinator.quota_level() == level


def test_quota_thresholds_come_from_the_options(integration, ha):
    options = {"quota_warn": 100, "quota_soft": 200, "quota_hard": 300}
    coordinator, client, session, store = build(integration, ha, options=options)
    fill(client, 250)
    assert coordinator.quota_level() == "soft"


@pytest.mark.parametrize(
    ("count", "key"), [(370, "quota_warn"), (390, "quota_soft"), (400, "quota_hard")]
)
def test_each_level_raises_its_own_repairs_issue(integration, ha, count, key):
    coordinator, client, session, store = build(integration, ha, status=[reading()])
    fill(client, count)

    coordinator.async_update_quota_state()

    issue = ha.issues["quota_E1"]
    assert issue["translation_key"] == key
    placeholders = issue["translation_placeholders"]
    assert placeholders["count"] == str(count)
    assert (placeholders["warn"], placeholders["soft"], placeholders["hard"]) == ("370", "390", "400")


def test_the_issue_clears_when_the_count_falls_back_below_warn(integration, ha):
    coordinator, client, session, store = build(integration, ha)
    fill(client, 380)
    coordinator.async_update_quota_state()
    assert "quota_E1" in ha.issues

    fill(client, 50)
    coordinator.async_update_quota_state()

    assert "quota_E1" not in ha.issues


def test_a_poll_updates_the_quota_issue(integration, ha):
    coordinator, client, session, store = build(integration, ha, status=[reading()])
    fill(client, 372)

    poll(coordinator)

    assert ha.issues["quota_E1"]["translation_key"] == "quota_warn"


def test_unloading_removes_the_quota_issue(integration, ha):
    coordinator, client, session, store = build(integration, ha)
    fill(client, 380)
    coordinator.async_update_quota_state()

    coordinator.async_clear_issue()

    assert ha.issues == {}


# ------------------------------------------------------------------ hard lock pauses polls


def test_at_the_hard_lock_no_status_request_goes_out(integration, ha):
    coordinator, client, session, store = build(integration, ha, status=[reading("17")])
    poll(coordinator)  # one real reading first
    before = coordinator.data
    # 399 entries (a poll needs room for a status read and a token renewal, so
    # this is the lock for one heater); the oldest ages out in about 100 s.
    now = time.time()
    client._sent.clear()
    client._sent.extend([(now - DAY + 100, "status")] + [(now - 50 - i * 0.001, "status") for i in range(398)])
    session.asked.clear()

    poll(coordinator)

    assert session.asked == []
    assert coordinator.data is before
    assert coordinator.last_update_success is True
    assert 100 <= coordinator.update_interval.total_seconds() <= 160


def test_polling_resumes_at_the_normal_interval_once_the_count_is_below_the_hard_lock(integration, ha):
    coordinator, client, session, store = build(integration, ha, status=[reading("17"), reading("65")])
    poll(coordinator)
    fill(client, 399)
    poll(coordinator)  # paused: 399 plus a status read and a renewal would pass 400
    assert coordinator.update_interval != coordinator.base_interval

    fill(client, 398)
    poll(coordinator)

    assert coordinator.data[SERIAL]["Cmd"] == "65"
    assert coordinator.update_interval == coordinator.base_interval


def test_the_pause_is_never_longer_than_an_hour_and_never_shorter_than_a_minute(integration, ha):
    coordinator, client, session, store = build(integration, ha)
    now = time.time()
    # Oldest entry ages out in 5 s: the pause is raised to the minimum.
    client._sent.clear()
    client._sent.extend([(now - DAY + 5, "status")] + [(now - 50 - i * 0.001, "status") for i in range(398)])
    poll(coordinator)
    assert coordinator.update_interval == timedelta(seconds=60)
    # All entries fresh: one hour at most, then look again.
    fill(client, 400, age=1)
    poll(coordinator)
    assert coordinator.update_interval == timedelta(seconds=3600)


def test_the_soft_lock_still_polls(integration, ha):
    coordinator, client, session, store = build(integration, ha, status=[reading()])
    fill(client, 395)

    poll(coordinator)

    assert session.asked == ["status"]


# ------------------------------------------------------------------ persistence


def test_the_request_log_is_saved_after_each_request(integration, ha):
    coordinator, client, session, store = build(integration, ha, status=[reading()])
    store.delayed.clear()

    poll(coordinator)

    assert len(store.delayed) >= 1
    func, delay = store.delayed[-1]
    assert delay > 0
    assert func()["sent"][-1][1] == "status"


def test_a_stored_log_is_restored_before_anything_is_counted(integration, ha):
    store = _Store(None, 1, "key")
    now = time.time()
    store.saved = {"counting_since": now - 7200, "sent": [[now - 60, "status"], [now - 30, "command"]]}
    client = client_with(load_full("api"), Session())

    asyncio.run(integration.async_restore_request_log(store, client))

    assert client.request_counts()["total"] == 2


def test_the_log_is_flushed_when_the_entry_unloads(integration, ha):
    coordinator, client, session, store = build(integration, ha, status=[reading()])
    poll(coordinator)

    asyncio.run(coordinator.async_shutdown())

    assert store.saved["sent"][-1][1] == "status"


# ------------------------------------------------------------------ delayed mode confirmation


def expect(coordinator, **fields):
    coordinator.async_expect_command(SERIAL, {k: str(v) for k, v in fields.items()})


def shown(coordinator, field="Cmd"):
    return coordinator.data[SERIAL][field]


def patch_display(coordinator, **fields):
    """What the water heater entity does when a command is accepted."""
    coordinator.data[SERIAL].update({k: str(v) for k, v in fields.items()})


def test_a_command_schedules_exactly_one_confirm_poll_about_20_seconds_later(integration, ha, const):
    coordinator, client, session, store = build(integration, ha, status=[reading("17")])
    poll(coordinator)

    expect(coordinator, Cmd=65)

    assert const.CONFIRM_POLL_DELAY == 20
    assert [t["delay"] for t in ha.timers] == [20]


def test_a_stale_reading_before_the_confirm_poll_does_not_flip_the_mode_back(integration, ha):
    # Measured 10.12.2026: 5 s after POST /holiday /status still showed the old Cmd.
    coordinator, client, session, store = build(integration, ha, status=[reading("17"), reading("17")])
    poll(coordinator)
    patch_display(coordinator, Cmd=65)
    expect(coordinator, Cmd=65)

    poll(coordinator)  # an ordinary poll lands first and still reports the old mode

    assert shown(coordinator) == "65"


def test_the_confirm_poll_is_the_truth_even_when_it_disagrees(integration, ha):
    coordinator, client, session, store = build(integration, ha, status=[reading("17"), reading("17")])
    poll(coordinator)
    patch_display(coordinator, Cmd=65)
    expect(coordinator, Cmd=65)

    asyncio.run(ha.timers[0]["action"](None))  # 20 s later: the device still says auto

    assert shown(coordinator) == "17"


def test_the_confirm_poll_keeps_the_new_mode_when_the_device_agrees(integration, ha):
    coordinator, client, session, store = build(integration, ha, status=[reading("17"), reading("65")])
    poll(coordinator)
    patch_display(coordinator, Cmd=65)
    expect(coordinator, Cmd=65)

    asyncio.run(ha.timers[0]["action"](None))

    assert shown(coordinator) == "65"


def test_after_the_confirm_poll_ordinary_polls_are_the_truth_again(integration, ha):
    coordinator, client, session, store = build(
        integration, ha, status=[reading("17"), reading("65"), reading("17")]
    )
    poll(coordinator)
    patch_display(coordinator, Cmd=65)
    expect(coordinator, Cmd=65)
    asyncio.run(ha.timers[0]["action"](None))

    poll(coordinator)  # the app changed it back meanwhile

    assert shown(coordinator) == "17"


def test_a_reading_that_already_matches_confirms_early_and_cancels_the_timer(integration, ha):
    coordinator, client, session, store = build(integration, ha, status=[reading("17"), reading("65"), reading("17")])
    poll(coordinator)
    patch_display(coordinator, Cmd=65)
    expect(coordinator, Cmd=65)

    poll(coordinator)  # the device caught up before the confirm poll
    assert ha.timers[0]["cancelled"] is True
    poll(coordinator)  # and a later change is believed

    assert shown(coordinator) == "17"


def test_a_second_command_replaces_the_pending_one(integration, ha):
    coordinator, client, session, store = build(integration, ha, status=[reading("17"), reading("17")])
    poll(coordinator)
    patch_display(coordinator, Cmd=65)
    expect(coordinator, Cmd=65)
    patch_display(coordinator, Cmd=3)
    expect(coordinator, Cmd=3)

    assert [t["cancelled"] for t in ha.timers] == [True, False]
    poll(coordinator)
    assert shown(coordinator) == "3"


def test_only_the_commanded_heater_is_held_back(integration, ha):
    two = DEVICES + [{"seriale": "S2", "nome": "Second", "type": "TMEC"}]
    coordinator, client, session, store = build(
        integration, ha, devices=two, status=[reading("17"), reading("17"), reading("17"), reading("9")]
    )
    poll(coordinator)
    patch_display(coordinator, Cmd=65)
    expect(coordinator, Cmd=65)

    poll(coordinator)

    assert coordinator.data["S1"]["Cmd"] == "65"
    assert coordinator.data["S2"]["Cmd"] == "9"


def test_the_confirm_poll_is_skipped_at_the_hard_lock(integration, ha):
    coordinator, client, session, store = build(integration, ha, status=[reading("17")])
    poll(coordinator)
    patch_display(coordinator, Cmd=65)
    expect(coordinator, Cmd=65)
    fill(client, 400)
    session.asked.clear()

    asyncio.run(ha.timers[0]["action"](None))

    assert session.asked == []
    assert shown(coordinator) == "65"


def test_the_confirm_poll_is_cancelled_on_shutdown(integration, ha):
    coordinator, client, session, store = build(integration, ha, status=[reading("17")])
    poll(coordinator)
    expect(coordinator, Cmd=65)

    asyncio.run(coordinator.async_shutdown())

    assert ha.timers[0]["cancelled"] is True


# ------------------------------------------------------------------ offline heater


def test_an_offline_heater_is_not_a_server_error(integration, ha):
    coordinator, client, session, store = build(integration, ha, status=[reading("17"), OFFLINE])
    poll(coordinator)

    poll(coordinator)

    assert coordinator.last_update_success is True
    assert coordinator.update_interval == coordinator.base_interval
    assert coordinator.rate_limited is False
    assert coordinator.offline == {SERIAL}
    # The last reading stays visible instead of vanishing.
    assert shown(coordinator, "T_Avg") == "50"


def test_a_heater_that_is_offline_from_the_start_still_sets_up(integration, ha):
    coordinator, client, session, store = build(integration, ha, status=[OFFLINE])

    poll(coordinator)

    assert coordinator.last_update_success is True
    assert coordinator.data == {SERIAL: {}}
    assert coordinator.offline == {SERIAL}


def test_the_heater_is_online_again_with_the_next_reading(integration, ha):
    coordinator, client, session, store = build(integration, ha, status=[OFFLINE, reading("65")])
    poll(coordinator)

    poll(coordinator)

    assert coordinator.offline == set()
    assert shown(coordinator) == "65"


def test_one_offline_heater_does_not_hide_the_other(integration, ha):
    two = DEVICES + [{"seriale": "S2", "nome": "Second", "type": "TMEC"}]
    coordinator, client, session, store = build(integration, ha, devices=two, status=[OFFLINE, reading("9")])

    poll(coordinator)

    assert coordinator.offline == {"S1"}
    assert coordinator.data["S2"]["Cmd"] == "9"


def test_offline_polling_keeps_the_normal_interval_after_a_backoff(integration, ha):
    coordinator, client, session, store = build(integration, ha, status=[Reply(500), OFFLINE])
    poll(coordinator)
    assert coordinator.update_interval > coordinator.base_interval

    poll(coordinator)

    assert coordinator.update_interval == coordinator.base_interval


def test_the_online_sensor_follows_the_heater(integration, ha, binary_sensor):
    coordinator, client, session, store = build(integration, ha, status=[reading("17"), OFFLINE])
    sensor = binary_sensor.ThermowattOnlineBinarySensor(coordinator, SERIAL)
    poll(coordinator)
    assert sensor.is_on is True

    poll(coordinator)

    assert sensor.is_on is False
    # The stand-in entity doesn't turn _attr_* into properties, so read them directly.
    assert sensor._attr_device_class == "connectivity"
    assert sensor._attr_unique_id == f"thermowatt_{SERIAL}_online"
    assert sensor._attr_entity_category == "diagnostic"


def test_the_online_sensor_is_registered_for_every_heater(integration, ha, binary_sensor):
    coordinator, client, session, store = build(integration, ha)
    added = []
    hass = SimpleNamespace(data={"thermowatt_smart": {"E1": coordinator}})
    entry = SimpleNamespace(entry_id="E1")

    asyncio.run(binary_sensor.async_setup_entry(hass, entry, added.extend))

    assert any(isinstance(e, binary_sensor.ThermowattOnlineBinarySensor) for e in added)
