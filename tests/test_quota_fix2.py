"""Second quota fix round: probe band, probe cost, minimum hard limit, clock jumps, wiring, failed setup."""
from __future__ import annotations

import asyncio
import sys
import threading
import time
from types import SimpleNamespace

import pytest
import voluptuous as vol

from conftest import _Store, load_full
from test_api_refresh import TOKENS, Reply, Session, client_with, expiring_token
from test_coordinator import DEVICES, build, fill, poll, reading
from test_quota_fixes import BrokenStore, FlowHass, FlowSession, flow_client

DAY = 86400


# ------------------------------------------------------------------ 1. no probe in the reserve band


def test_no_probe_goes_out_in_the_reserve_band_below_the_hard_limit(integration, ha):
    # One heater: polls pause from 399 on, but the hard limit is 400. Those
    # last requests belong to `off` and `auto`, not to a probe.
    coordinator, client, session, store = build(integration, ha, status=[reading()])
    fill(client, 399)
    poll(coordinator)
    coordinator._next_probe = time.time() - 1

    poll(coordinator)

    assert session.asked == []
    assert client.request_counts()["total"] == 399
    assert coordinator.command_refusal("off") is None  # still room for off


def test_the_probe_clock_only_starts_at_the_hard_limit(integration, ha):
    coordinator, client, session, store = build(integration, ha, status=[reading()])
    fill(client, 399)
    poll(coordinator)
    assert coordinator._next_probe is None

    fill(client, 400)
    poll(coordinator)
    assert coordinator._next_probe is not None


def test_the_probe_clock_is_dropped_when_the_count_leaves_the_hard_limit(integration, ha):
    coordinator, client, session, store = build(integration, ha, status=[reading()])
    fill(client, 400)
    poll(coordinator)
    assert coordinator._next_probe is not None

    fill(client, 399)  # aged below the hard limit, still in the reserve band
    poll(coordinator)

    assert coordinator._next_probe is None  # no stale clock that probes the moment 400 is reached again


def test_a_cloud_refusal_allows_the_probe_below_the_hard_limit(integration, ha):
    coordinator, client, session, store = build(integration, ha, status=[reading()])
    fill(client, 399)
    coordinator.rate_limited = True
    poll(coordinator)  # starts the probe clock
    coordinator._next_probe = time.time() - 1

    poll(coordinator)

    assert session.asked == ["status"]


def test_a_probe_may_run_a_few_seconds_early(integration):
    coordinator = build(integration, None)[0]
    now = time.time()
    coordinator._next_probe = now + 3
    assert coordinator._probe_due(now) is True
    coordinator._next_probe = now + 30
    assert coordinator._probe_due(now) is False


def test_an_empty_device_list_never_raises_in_the_probe(integration, ha):
    coordinator, client, session, store = build(integration, ha, status=[reading()], devices=[])
    fill(client, 400)
    poll(coordinator)
    coordinator._next_probe = time.time() - 1

    poll(coordinator)  # no StopIteration, nothing sent

    assert session.asked == []


# ------------------------------------------------------------------ 2. what a probe really costs


def test_a_probe_with_an_expired_token_counts_the_renewal_and_the_status(integration, ha):
    coordinator, client, session, store = build(integration, ha, status=[reading()])
    session.replies["refresh"] = [Reply(200, TOKENS)]
    poll(coordinator)  # a good reading first (also arms the refresh budget)
    session.asked.clear()
    session.replies["status"] = [reading()]
    fill(client, 400)
    poll(coordinator)
    client._access_token = expiring_token(-10)  # the hour of pause let it expire
    coordinator._next_probe = time.time() - 1

    poll(coordinator)

    assert session.asked == ["refresh", "status"]
    counts = client.request_counts()
    assert (counts["token_renewal"], counts["total"]) == (1, 402)  # 400 filled + renewal + status


def test_a_probe_through_the_401_path_costs_three_requests(integration, ha):
    coordinator, client, session, store = build(integration, ha, status=[reading()])
    poll(coordinator)
    session.asked.clear()
    session.replies["status"] = [Reply(401), reading()]
    session.replies["refresh"] = [Reply(200, TOKENS)]
    fill(client, 400)
    poll(coordinator)
    coordinator._next_probe = time.time() - 1

    poll(coordinator)

    assert session.asked == ["status", "refresh", "status"]
    assert client.request_counts()["total"] == 403


def test_a_probe_that_succeeds_keeps_the_lock_for_at_least_the_pause(integration, ha):
    coordinator, client, session, store = build(integration, ha, status=[reading(), reading("65")])
    poll(coordinator)
    fill(client, 400)
    poll(coordinator)
    coordinator._next_probe = time.time() - 1

    poll(coordinator)

    pause = coordinator._hard_lock_pause()
    assert pause is not None
    assert coordinator.update_interval.total_seconds() >= pause
    assert coordinator.update_interval != coordinator.base_interval


# ------------------------------------------------------------------ 3. a hard limit that can be met


def test_a_hard_limit_below_the_minimum_is_not_valid(quota):
    assert quota.thresholds_valid(1, 2, 99) is False
    assert quota.thresholds_valid(1, 2, 100) is True
    assert quota.thresholds_valid(50, 80, 100) is True
    assert quota.thresholds_valid(50, 80, 99) is False


def test_saved_options_with_a_tiny_hard_limit_fall_back_to_the_old_numbers(quota):
    got = quota.thresholds_from_options({"quota_warn": 10, "quota_soft": 20, "quota_hard": 30})
    assert (got.warn, got.soft, got.hard) == (370, 390, 400)


def options_flow(config_flow):
    flow = config_flow.ThermowattOptionsFlow()
    flow.hass = SimpleNamespace(config_entries=SimpleNamespace(async_get_entry=lambda entry_id: None))
    flow.handler = "E1"
    return flow


def good_input(**changes):
    return {"element_kw": 3.6, "poll_interval": 600, "quota_warn": 200, "quota_soft": 230,
            "quota_hard": 400, **changes}


def test_the_options_form_refuses_a_hard_limit_below_100(config_flow):
    form = asyncio.run(options_flow(config_flow).async_step_init(None))
    with pytest.raises(vol.Invalid):
        form["data_schema"](good_input(quota_warn=10, quota_soft=20, quota_hard=99))
    assert form["data_schema"](good_input(quota_warn=10, quota_soft=20, quota_hard=100))["quota_hard"] == 100


def test_a_tiny_hard_limit_shows_its_own_error_instead_of_saving(config_flow):
    result = asyncio.run(
        options_flow(config_flow).async_step_init(good_input(quota_warn=10, quota_soft=20, quota_hard=30))
    )

    assert result["type"] == "form"
    assert result["errors"] == {"base": "quota_hard_too_low"}


def test_the_error_has_a_translation():
    import json
    import pathlib

    path = pathlib.Path(__file__).resolve().parents[1] / "custom_components" / "thermowatt_smart" / "translations" / "en.json"
    errors = json.loads(path.read_text(encoding="utf-8"))["options"]["error"]
    assert "100" in errors["quota_hard_too_low"]


# ------------------------------------------------------------------ 4. clock jumps at runtime


def test_stamps_from_the_future_count_as_now_while_running(api):
    now = time.time()
    client = client_with(api, Session())
    client._sent.extend((now + 365 * DAY, "status") for _ in range(400))

    # A year of 24 h windows would pass before they aged out: they are clamped.
    assert client.request_counts()["total"] == 400
    assert max(stamp for stamp, _ in client._sent) <= time.time()
    assert client.seconds_until_below(399) <= DAY
    assert client.seconds_until_below(399, now=time.time() + DAY + 1) == 0.0
    assert sorted(client._sent) == list(client._sent)


def test_a_clamped_log_ages_out_and_an_export_has_no_future_stamps(api):
    now = time.time()
    client = client_with(api, Session())
    client._sent.extend([(now - 50, "status"), (now + 9 * DAY, "status")])

    exported = client.export_log()

    assert all(stamp <= time.time() for stamp, _ in exported["sent"])
    assert [kind for _, kind in exported["sent"]] == ["status", "status"]


# ------------------------------------------------------------------ 5. wiring of the flows


class WiredHass(FlowHass):
    def __init__(self, entry_client) -> None:
        self.data = {"thermowatt_smart": {"E1": SimpleNamespace(client=entry_client)}}
        self.updated: list[dict] = []
        self.config_entries = SimpleNamespace(
            async_update_entry=lambda entry, **changes: self.updated.append(changes)
        )


def wired_flow(config_flow, entry, entry_client):
    flow = config_flow.ThermowattConfigFlow()
    flow.hass = WiredHass(entry_client)
    flow.async_abort = lambda reason: {"type": "abort", "reason": reason}
    flow.async_show_form = lambda **kwargs: {"type": "form", **kwargs}
    flow._get_reauth_entry = lambda: entry
    flow._get_reconfigure_entry = lambda: entry
    return flow


def loaded_entry():
    return SimpleNamespace(
        entry_id="E1",
        unique_id="a@b.invalid",
        update_listeners=[object()],
        data={
            "email": "a@b.invalid", "app_version": "3.16", "device_uuid": "install",
            "access_token": "old", "refresh_token": "old", "devices": [{"seriale": "S1"}],
        },
    )


def test_reauth_counts_its_login_in_the_running_entry_log(config_flow, api, monkeypatch):
    flow_client(config_flow, monkeypatch, FlowSession(login=[Reply(200, TOKENS)]))
    entry_client = client_with(api, Session())
    flow = wired_flow(config_flow, loaded_entry(), entry_client)

    result = asyncio.run(flow.async_step_reauth_confirm({"password": "pw", "app_version": "3.16"}))

    assert result == {"type": "abort", "reason": "reauth_successful"}
    assert entry_client.request_counts()["login"] == 1


def test_reconfigure_counts_login_and_user_info_in_the_running_entry_log(config_flow, api, monkeypatch):
    session = FlowSession(
        login=[Reply(200, TOKENS)],
        **{"user-info": [Reply(200, {"result": {"termostati": [{"seriale": "S1"}]}})]},
    )
    flow_client(config_flow, monkeypatch, session)
    entry_client = client_with(api, Session())
    flow = wired_flow(config_flow, loaded_entry(), entry_client)

    result = asyncio.run(
        flow.async_step_reconfigure({"email": "a@b.invalid", "password": "pw", "app_version": "3.16"})
    )

    assert result == {"type": "abort", "reason": "reconfigure_successful"}
    counts = entry_client.request_counts()
    assert (counts["login"], counts["device_list"], counts["total"]) == (1, 1, 2)


# ------------------------------------------------------------------ 6. setup


class SetupHass:
    def __init__(self) -> None:
        self.data: dict = {}
        self.forwarded: list = []
        self.loop = SimpleNamespace(call_soon_threadsafe=lambda func, *args: func(*args))
        self.config_entries = SimpleNamespace(
            async_update_entry=self._update, async_forward_entry_setups=self._forward
        )

    def _update(self, entry, **changes):
        if "data" in changes:
            entry.data = changes["data"]

    async def _forward(self, entry, platforms):
        self.forwarded.append(platforms)

    async def async_add_executor_job(self, func, *args):
        return func(*args)


class SetupEntry:
    entry_id = "E1"
    options: dict = {}

    def __init__(self) -> None:
        self.data = {
            "email": "a@b.invalid", "app_version": "3.16", "device_uuid": "install",
            "access_token": "access", "refresh_token": "refresh",
        }
        self.unloaders: list = []

    def add_update_listener(self, listener):
        return lambda: None

    def async_on_unload(self, func):
        self.unloaders.append(func)


def wire_setup(integration, monkeypatch, session, store):
    api = load_full("api")

    def make(email, password, device_uuid, app_version, access_token=None, refresh_token=None):
        return client_with(api, session)

    monkeypatch.setattr(integration, "ThermowattClient", make)
    monkeypatch.setattr(integration, "request_log_store", lambda hass, entry: store)


HEATERS = Reply(200, {"result": {"termostati": [{"seriale": "S1", "nome": "Heater", "type": "TMEC"}]}})


def test_setup_with_an_unreadable_store_still_runs_with_an_empty_log(integration, ha, monkeypatch, caplog):
    plan = Reply(200, {"result": {"Time_prg": "0", **{f"DayPrg_{i}": "30" * 24 for i in range(7)}}})
    session = Session(status=[reading()], **{"user-info": [HEATERS], "raw-temperatures": [plan]})
    wire_setup(integration, monkeypatch, session, BrokenStore(None, 1, "key"))
    hass, entry = SetupHass(), SetupEntry()

    assert asyncio.run(integration.async_setup_entry(hass, entry)) is True

    coordinator = hass.data["thermowatt_smart"]["E1"]
    # user-info, one status and the first read of the weekly plan; nothing restored
    assert coordinator.client.request_counts()["total"] == 3
    assert hass.forwarded
    assert "request log" in caplog.text.lower()


def test_a_failed_setup_still_saves_the_requests_it_spent(integration, ha, monkeypatch):
    session = Session(**{"user-info": [Reply(503)]})
    store = _Store(None, 1, "key")
    wire_setup(integration, monkeypatch, session, store)
    not_ready = sys.modules["homeassistant.exceptions"].ConfigEntryNotReady

    with pytest.raises(not_ready):
        asyncio.run(integration.async_setup_entry(SetupHass(), SetupEntry()))

    assert [kind for _, kind in store.saved["sent"]] == ["device_list"]


def test_the_next_setup_attempt_starts_from_what_the_failed_one_saved(integration, ha, monkeypatch):
    store = _Store(None, 1, "key")
    not_ready = sys.modules["homeassistant.exceptions"].ConfigEntryNotReady
    for _ in range(3):
        session = Session(**{"user-info": [Reply(503)]})
        wire_setup(integration, monkeypatch, session, store)
        with pytest.raises(not_ready):
            asyncio.run(integration.async_setup_entry(SetupHass(), SetupEntry()))

    assert len(store.saved["sent"]) == 3


class SaveFails(_Store):
    async def async_save(self, data):
        raise RuntimeError("disk full")


def test_a_failing_save_never_hides_the_setup_failure(integration, ha, monkeypatch, caplog):
    session = Session(**{"user-info": [Reply(503)]})
    wire_setup(integration, monkeypatch, session, SaveFails(None, 1, "key"))
    not_ready = sys.modules["homeassistant.exceptions"].ConfigEntryNotReady

    with pytest.raises(not_ready):
        asyncio.run(integration.async_setup_entry(SetupHass(), SetupEntry()))

    assert "failed setup" in caplog.text


# ------------------------------------------------------------------ 7. the command lock under real concurrency


def test_a_second_command_waits_for_the_first_and_is_then_refused(integration, ha):
    coordinator, client, session, store = build(integration, ha)
    fill(client, 399)  # one request left under the hard limit
    sent: list[str] = []
    results: dict[str, str | None] = {}

    def slow_first() -> None:
        time.sleep(0.4)  # the request is only counted when it goes out, at the end
        client._sent.append((time.time(), "command"))  # takes the last free request
        sent.append("first")

    def second() -> None:
        sent.append("second")

    def run(name, func):
        results[name] = coordinator.send_command("auto", func)

    first = threading.Thread(target=run, args=("first", slow_first))
    other = threading.Thread(target=run, args=("second", second))
    first.start()
    time.sleep(0.1)  # the first command is inside, holding the lock
    other.start()
    first.join()
    other.join()

    assert sent == ["first"]
    assert results["first"] is None
    assert results["second"] is not None and "hard limit" in results["second"]
