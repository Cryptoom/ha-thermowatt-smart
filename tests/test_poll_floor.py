"""Polling never faster than every 10 minutes (Thermowatt support, 11.12.2026)."""
from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import timedelta

import pytest

from conftest import PKG_DIR, load_full
from helpers_schedule import REAL_PLAN, SERIAL, Cloud, build, ok


def run(coroutine):
    return asyncio.run(coroutine)


# ------------------------------------------------------------------ the floor


def test_the_floor_and_the_default_are_ten_minutes(const):
    assert const.MIN_POLL_INTERVAL == 600
    assert const.DEFAULT_POLL_INTERVAL == 600


def test_nothing_saved_means_600(integration, ha):
    coordinator, client = build(integration, Cloud())

    assert coordinator.base_interval == timedelta(seconds=600)
    assert coordinator.update_interval == timedelta(seconds=600)


@pytest.mark.parametrize("saved", [60, 240, 300, 599])
def test_a_saved_interval_below_the_floor_is_raised_when_the_entry_loads(integration, ha, saved):
    coordinator, client = build(integration, Cloud(), options={"poll_interval": saved})

    assert coordinator.base_interval == timedelta(seconds=600)
    assert coordinator.update_interval == timedelta(seconds=600)
    assert coordinator.normal_interval() == timedelta(seconds=600)


@pytest.mark.parametrize("saved", [600, 900, 3600])
def test_a_saved_interval_at_or_above_the_floor_is_kept(integration, ha, saved):
    coordinator, client = build(integration, Cloud(), options={"poll_interval": saved})

    assert coordinator.base_interval == timedelta(seconds=saved)


def test_the_clamp_is_logged_once_at_info_level_without_a_warning(integration, ha, caplog):
    with caplog.at_level(logging.DEBUG):
        build(integration, Cloud(), options={"poll_interval": 240})

    records = [r for r in caplog.records if "below the 600 s minimum" in r.getMessage()]
    assert len(records) == 1 and records[0].levelno == logging.INFO


def test_a_valid_interval_logs_nothing_about_the_floor(integration, ha, caplog):
    with caplog.at_level(logging.DEBUG):
        build(integration, Cloud(), options={"poll_interval": 600})

    assert not [r for r in caplog.records if "minimum" in r.getMessage()]


def test_the_token_is_renewed_a_minute_before_the_poll_interval_is_over(integration, ha):
    coordinator, client = build(integration, Cloud())
    slow, slow_client = build(integration, Cloud(), options={"poll_interval": 900})

    assert client.refresh_margin == 660
    assert slow_client.refresh_margin == 960


# ------------------------------------------------------------------ the options form


def test_the_options_form_enforces_the_floor(config_flow):
    import voluptuous as vol
    from test_holiday import good, options_flow

    schema = run(options_flow(config_flow).async_step_init(None))["data_schema"]

    assert schema(good(poll_interval=600))["poll_interval"] == 600
    for bad in (599, 300, 240):
        with pytest.raises(vol.Invalid):
            schema(good(poll_interval=bad))


def test_an_old_saved_interval_starts_the_form_at_the_floor(config_flow):
    from types import SimpleNamespace

    from test_holiday import options_flow

    flow = options_flow(config_flow)
    flow.hass.config_entries = SimpleNamespace(async_get_entry=lambda _id: SimpleNamespace(options={"poll_interval": 240}))
    schema = run(flow.async_step_init(None))["data_schema"]

    # The form is rebuilt from the saved values: an empty submission shows the interval it would save.
    marker = next(key for key in schema.schema if str(key) == "poll_interval")
    assert marker.default() == 600


# ------------------------------------------------------------------ no fast polling of any kind


def test_the_adaptive_option_is_gone_from_the_form_and_the_text(config_flow):
    from test_holiday import good, options_flow

    schema = run(options_flow(config_flow).async_step_init(None))["data_schema"]
    options = json.loads((PKG_DIR / "translations" / "en.json").read_text())["options"]["step"]["init"]

    assert "adaptive_poll" not in {str(key) for key in schema.schema}
    assert "adaptive_poll" not in options["data"] and "adaptive_poll" not in options["data_description"]


@pytest.mark.parametrize("hour", [5, 7, 12, 18])
def test_a_stored_adaptive_option_changes_nothing(integration, ha, hour):
    import datetime as dt
    from helpers_schedule import NICOSIA

    coordinator, client = build(integration, Cloud(), options={"adaptive_poll": True})
    coordinator.schedules[SERIAL].plan = load_full("schedule").parse_plan(REAL_PLAN)
    coordinator._local_now = lambda: dt.datetime(2026, 12, 10, hour, 30, tzinfo=NICOSIA)

    assert coordinator.normal_interval() == timedelta(seconds=600)
    assert client.refresh_margin == 660


def test_a_command_does_not_speed_polling_up(integration, ha, monkeypatch):
    coordinator, client = build(integration, Cloud(), options={"adaptive_poll": True})
    clock = [1_000_000.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])

    coordinator.async_expect_command(SERIAL, {"Cmd": "17"})

    assert coordinator.normal_interval() == timedelta(seconds=600)
    assert coordinator.update_interval == timedelta(seconds=600)
    assert [t["delay"] for t in ha.timers] == [20]  # exactly one confirm read, nothing faster


def test_a_poll_after_a_command_keeps_the_base_interval(integration, ha):
    cloud = Cloud({("GET", "/status"): [ok({"T_Avg": "50", "Cmd": "17"})]})
    coordinator, client = build(integration, cloud, options={"adaptive_poll": True})
    coordinator.async_expect_command(SERIAL, {"Cmd": "17"})

    run(coordinator._async_update_data())

    assert coordinator.update_interval == timedelta(seconds=600)


def test_the_confirm_read_is_one_request_and_the_next_poll_is_a_full_interval_later(integration, ha):
    cloud = Cloud({("GET", "/status"): [ok({"T_Avg": "50", "Cmd": "17"})]})
    coordinator, client = build(integration, cloud)
    coordinator.async_expect_command(SERIAL, {"Cmd": "17"})

    run(ha.timers[0]["action"](None))

    assert cloud.paths == ["GET /status"]
    assert coordinator.update_interval == timedelta(seconds=600)


def test_backoff_after_an_error_is_never_below_the_floor_on_recovery(integration, ha):
    cloud = Cloud({("GET", "/status"): [ok({"T_Avg": "50", "Cmd": "17"})]})
    coordinator, client = build(integration, cloud)
    coordinator.update_interval = timedelta(seconds=1200)  # as after repeated errors

    run(coordinator._async_update_data())

    assert coordinator.update_interval == timedelta(seconds=600)
