"""The reserve for the phone apps, and the cloud's own lock coming before our counter."""
from __future__ import annotations

import asyncio
import time

import pytest

from test_api_refresh import Reply
from test_coordinator import DAILY, SERIAL, build, poll, reading

TOO_MANY = Reply(429, {"error": "Too many requests"}, {"Retry-After": "30"})


def run(coroutine):
    return asyncio.run(coroutine)


def test_the_new_defaults_leave_room_for_the_apps(const, quota):
    assert (const.DEFAULT_QUOTA_WARN, const.DEFAULT_QUOTA_SOFT, const.DEFAULT_QUOTA_HARD) == (200, 230, 250)
    assert quota.QuotaThresholds() == quota.QuotaThresholds(200, 230, 250)
    assert 86400 // const.DEFAULT_POLL_INTERVAL + 16 < const.DEFAULT_QUOTA_WARN  # a day of polling stays below the warning


def test_a_saved_entry_keeps_its_own_numbers(quota):
    kept = quota.thresholds_from_options({"quota_warn": 370, "quota_soft": 390, "quota_hard": 400})

    assert (kept.warn, kept.soft, kept.hard) == (370, 390, 400)


def test_an_entry_without_numbers_keeps_the_numbers_it_ran_on(quota):
    got = quota.thresholds_from_options({})

    assert (got.warn, got.soft, got.hard) == (370, 390, 400)


# ------------------------------------------------------------------ the cloud's lock comes first


@pytest.mark.parametrize("lock", [DAILY, TOO_MANY], ids=["daily-200-body", "http-429"])
def test_while_the_cloud_refuses_nothing_goes_out_even_with_a_low_counter(integration, ha, lock, monkeypatch):
    coordinator, client, session, store = build(integration, ha, status=[lock, reading()])
    poll(coordinator)
    assert coordinator.rate_limited is True and coordinator.quota_sent() < 10  # our own counter is far below any limit
    asked = list(session.asked)

    poll(coordinator)  # an early, manual or confirm-driven refresh
    poll(coordinator)

    assert session.asked == asked


def test_only_the_scheduled_poll_after_the_backoff_goes_out_as_the_probe(integration, ha, monkeypatch):
    coordinator, client, session, store = build(integration, ha, status=[DAILY, reading()])
    poll(coordinator)
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + 3700)

    poll(coordinator)

    assert session.asked.count("status") == 2 and coordinator.rate_limited is False


def test_just_before_the_probe_time_it_is_still_held(integration, ha, monkeypatch):
    coordinator, client, session, store = build(integration, ha, status=[DAILY, reading()])
    poll(coordinator)
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + 3500)

    poll(coordinator)

    assert session.asked.count("status") == 1 and coordinator.rate_limited is True


def test_a_confirm_read_is_skipped_while_the_cloud_refuses(integration, ha):
    coordinator, client, session, store = build(integration, ha, status=[reading(), DAILY, reading()])
    poll(coordinator)
    coordinator.async_expect_command(SERIAL, {"Cmd": "3"})
    coordinator.rate_limited = True  # the cloud refused in the meantime
    asked = list(session.asked)

    run(ha.timers[-1]["action"](None))

    assert session.asked == asked and SERIAL not in coordinator._pending


def test_commands_and_plan_reads_wait_too_with_a_low_counter(integration, ha):
    from helpers_schedule import REAL_PLAN, Cloud, heater, ok

    cloud = Cloud({("GET", "/status"): [DAILY], ("POST", "/auto"): [ok()], ("GET", "/auto/raw-temperatures"): [ok(REAL_PLAN)]})
    entity, cloud = heater(integration, cloud)
    run(entity.coordinator.async_refresh())
    assert entity.coordinator.rate_limited is True
    before = len(cloud.requests)

    with pytest.raises(Exception, match="rate limiting"):
        run(entity.async_set_operation_mode("auto"))
    run(entity.coordinator.async_read_schedule("S1"))

    assert len(cloud.requests) == before
