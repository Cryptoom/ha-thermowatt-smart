"""The request quota: thresholds, the persistent 24 h request log, the options form."""
from __future__ import annotations

import time

import pytest
import voluptuous as vol

from test_api_refresh import Reply, Session, client_with

DAY = 86400


# ------------------------------------------------------------------ thresholds


def test_default_thresholds_are_370_390_400(const):
    assert (const.DEFAULT_QUOTA_WARN, const.DEFAULT_QUOTA_SOFT, const.DEFAULT_QUOTA_HARD) == (370, 390, 400)
    assert not hasattr(const, "COMMAND_QUOTA_GUARD")


@pytest.mark.parametrize(
    ("sent", "level"),
    [(0, "ok"), (369, "ok"), (370, "warn"), (389, "warn"), (390, "soft"), (399, "soft"),
     (400, "hard"), (1500, "hard")],
)
def test_level_by_request_count(quota, sent, level):
    assert quota.QuotaThresholds(370, 390, 400).level(sent) == level


def test_thresholds_scale_with_the_number_of_heaters(quota):
    scaled = quota.QuotaThresholds(370, 390, 400).scaled(2)
    assert (scaled.warn, scaled.soft, scaled.hard) == (740, 780, 800)
    # No heaters never scales below one.
    assert quota.QuotaThresholds(370, 390, 400).scaled(0).hard == 400


def test_options_set_the_thresholds(quota):
    got = quota.thresholds_from_options({"quota_warn": 100, "quota_soft": 120, "quota_hard": 150})
    assert (got.warn, got.soft, got.hard) == (100, 120, 150)


@pytest.mark.parametrize(
    "options",
    [
        {},
        {"quota_warn": 400, "quota_soft": 390, "quota_hard": 380},  # wrong order
        {"quota_warn": 390, "quota_soft": 390, "quota_hard": 400},  # warn must stay below soft
        {"quota_warn": 0, "quota_soft": 390, "quota_hard": 400},
        {"quota_warn": "x", "quota_soft": 390, "quota_hard": 400},
        {"quota_warn": 370},  # partial
    ],
)
def test_unusable_option_values_fall_back_to_the_defaults(quota, options):
    got = quota.thresholds_from_options(options)
    assert (got.warn, got.soft, got.hard) == (370, 390, 400)


def test_soft_may_equal_hard(quota):
    got = quota.thresholds_from_options({"quota_warn": 100, "quota_soft": 150, "quota_hard": 150})
    assert (got.warn, got.soft, got.hard) == (100, 150, 150)
    assert got.level(150) == "hard"


@pytest.mark.parametrize("command", ["auto", "off", "eco", "manual", "holiday", "temperature"])
@pytest.mark.parametrize("level", ["ok", "warn"])
def test_every_command_goes_out_below_the_soft_lock(quota, level, command):
    assert quota.command_refusal(level, command, 380, quota.QuotaThresholds(370, 390, 400)) is None


@pytest.mark.parametrize("command", ["auto", "off"])
def test_soft_lock_still_allows_auto_and_off(quota, command):
    assert quota.command_refusal("soft", command, 392, quota.QuotaThresholds(370, 390, 400)) is None


@pytest.mark.parametrize("command", ["eco", "manual", "holiday", "temperature"])
def test_soft_lock_refuses_the_other_commands_with_a_clear_message(quota, command):
    message = quota.command_refusal("soft", command, 392, quota.QuotaThresholds(370, 390, 400))
    assert message is not None
    assert "392" in message and "auto" in message and "off" in message


@pytest.mark.parametrize("command", ["auto", "off", "eco", "manual", "holiday", "temperature"])
def test_hard_lock_refuses_everything(quota, command):
    message = quota.command_refusal("hard", command, 401, quota.QuotaThresholds(370, 390, 400))
    assert message is not None
    assert "401" in message


# ------------------------------------------------------------------ the persistent log


def filled(api, entries):
    client = client_with(api, Session())
    client._sent.extend(entries)
    return client


def test_the_log_survives_a_restart(api):
    now = time.time()
    first = filled(api, [(now - 100, "status"), (now - 50, "command")])
    first.counting_since = now - 5000
    saved = first.export_log()

    second = client_with(api, Session())
    second.load_log(saved)

    assert second.request_counts()["total"] == 2
    assert second.request_counts()["command"] == 1
    assert second.counting_since == pytest.approx(now - 5000)


def test_the_log_is_plain_json(api):
    import json

    now = time.time()
    saved = filled(api, [(now - 10, "status")]).export_log()
    assert json.loads(json.dumps(saved)) == saved


def test_entries_older_than_24_hours_are_dropped_on_load(api):
    now = time.time()
    client = client_with(api, Session())
    client.load_log({"counting_since": now - 3 * DAY,
                     "sent": [[now - DAY - 1, "status"], [now - DAY + 60, "status"], [now - 5, "command"]]})
    assert client.request_counts()["total"] == 2


@pytest.mark.parametrize(
    "saved",
    [None, {}, {"sent": "x"}, {"sent": [["a", "status"], [1], None, [True, "status"], [float("nan"), "status"]]},
     {"sent": [[time.time() + 10 * DAY, "status"]]}, []],
)
def test_a_damaged_log_is_ignored_not_fatal(api, saved):
    client = client_with(api, Session())
    client.load_log(saved)
    assert client.request_counts()["total"] == 0


def test_unknown_request_kinds_are_not_trusted(api):
    now = time.time()
    client = client_with(api, Session())
    client.load_log({"sent": [[now - 5, "something-new"]]})
    assert client.request_counts()["total"] == 1
    assert client.request_counts()["something-new"] == 1


def test_loading_keeps_what_was_already_counted_in_time_order(api):
    now = time.time()
    client = filled(api, [(now - 1, "device_list")])
    client.load_log({"sent": [[now - 500, "status"], [now - 200, "status"]]})
    assert [kind for _, kind in client._sent] == ["status", "status", "device_list"]


def test_every_request_is_reported_so_the_log_can_be_saved(api):
    calls = []
    session = Session(status=[Reply(200, {"result": {"T_Avg": "50"}})])
    client = client_with(api, session)
    client.on_request = lambda: calls.append(1)
    client.get_status("serial")
    assert calls == [1]


def test_a_request_that_fails_in_transit_is_still_counted_and_reported(api):
    import requests

    class Broken:
        def request(self, *args, **kwargs):
            raise requests.ConnectionError("down")

    calls = []
    client = client_with(api, Broken())
    client.on_request = lambda: calls.append(1)
    with pytest.raises(api.ThermowattApiError):
        client.get_status("serial")
    assert client.request_counts()["total"] == 1
    assert calls == [1]


def test_the_request_is_counted_before_it_is_sent(api):
    seen = []

    class Watching:
        def request(self, method, url, **kwargs):
            seen.append(client.request_counts()["total"])
            return Reply(200, {"result": {"T_Avg": "50"}})

    client = client_with(api, Watching())
    client.get_status("serial")
    assert seen == [1]


def test_a_failing_save_hook_never_breaks_a_request(api):
    def boom():
        raise RuntimeError("storage gone")

    client = client_with(api, Session(status=[Reply(200, {"result": {"T_Avg": "50"}})]))
    client.on_request = boom
    assert client.get_status("serial") == {"T_Avg": "50"}


def test_seconds_until_the_count_drops_below_a_limit(api):
    now = time.time()
    client = filled(api, [(now - DAY + 100, "status"), (now - DAY + 200, "status"), (now - 10, "status")])
    # 3 entries; below 3 needs one to age out (the oldest, in 100 s).
    assert client.seconds_until_below(3, now) == pytest.approx(100)
    # Below 2 needs two to age out: the second one decides.
    assert client.seconds_until_below(2, now) == pytest.approx(200)
    # Already below: nothing to wait for.
    assert client.seconds_until_below(4, now) == 0
    assert client.seconds_until_below(10, now) == 0


# ------------------------------------------------------------------ the options form


class Hass:
    class config_entries:
        @staticmethod
        def async_get_entry(entry_id):
            return Entry


class Entry:
    options: dict = {}


def options_flow(config_flow):
    flow = config_flow.ThermowattOptionsFlow()
    flow.hass = Hass()
    flow.handler = "E1"
    return flow


import asyncio  # noqa: E402


def run(coro):
    return asyncio.run(coro)


def test_the_form_offers_the_quota_thresholds_with_their_defaults(config_flow):
    form = run(options_flow(config_flow).async_step_init(None))
    filled_in = form["data_schema"]({"element_kw": 3.6, "poll_interval": 300})
    assert (filled_in["quota_warn"], filled_in["quota_soft"], filled_in["quota_hard"]) == (370, 390, 400)


def test_the_form_starts_from_the_saved_thresholds(config_flow):
    Entry.options = {"quota_warn": 100, "quota_soft": 120, "quota_hard": 150}
    try:
        form = run(options_flow(config_flow).async_step_init(None))
        filled_in = form["data_schema"]({"element_kw": 3.6, "poll_interval": 300})
        assert (filled_in["quota_warn"], filled_in["quota_soft"], filled_in["quota_hard"]) == (100, 120, 150)
    finally:
        Entry.options = {}


def good_input(**changes):
    return {"element_kw": 3.6, "poll_interval": 300, "quota_warn": 370, "quota_soft": 390,
            "quota_hard": 400, **changes}


def test_thresholds_in_the_right_order_are_saved(config_flow):
    result = run(options_flow(config_flow).async_step_init(good_input(quota_warn=100, quota_soft=150)))
    assert result["type"] == "create_entry"
    assert result["data"]["quota_warn"] == 100


@pytest.mark.parametrize(
    "changes",
    [
        {"quota_warn": 400, "quota_soft": 390, "quota_hard": 380},
        {"quota_warn": 390, "quota_soft": 390},
        {"quota_soft": 410},  # soft above hard
    ],
)
def test_thresholds_in_the_wrong_order_show_an_error_instead_of_saving(config_flow, changes):
    result = run(options_flow(config_flow).async_step_init(good_input(**changes)))
    assert result["type"] == "form"
    assert result["errors"] == {"base": "quota_thresholds_order"}


def test_a_threshold_below_one_is_not_accepted_by_the_schema(config_flow):
    form = run(options_flow(config_flow).async_step_init(None))
    with pytest.raises(vol.Invalid):
        form["data_schema"](good_input(quota_warn=0))
