"""Quota guard fixes: account-wide limits, hourly probe, reserve, restore, counting gaps."""
from __future__ import annotations

import asyncio
import time

import pytest

from conftest import _Store, load_full
from test_api_refresh import TOKENS, Reply, Session, client_with, expiring_token
from test_command_quota_guard import DEVICES, heater, refused
from test_coordinator import DEVICES as ONE_HEATER, build, fill, poll, reading
from test_setpoint_cap import SERIAL, Client

DAY = 86400
TWO = ONE_HEATER + [{"seriale": "S2", "nome": "Second", "type": "TMEC"}]
THREE = TWO + [{"seriale": "S3", "nome": "Third", "type": "TMEC"}]


# ------------------------------------------------------------------ 1. account-wide limits


def test_the_limits_do_not_grow_with_the_number_of_heaters(integration, ha, quota):
    coordinator, client, session, store = build(integration, ha, devices=TWO)

    assert (coordinator.quota_limits.warn, coordinator.quota_limits.hard) == (370, 400)
    fill(client, 370)
    assert coordinator.quota_level() == "warn"
    fill(client, 400)
    assert coordinator.quota_level() == "hard"
    assert not hasattr(quota.QuotaThresholds, "scaled")


def test_two_heaters_are_locked_at_the_same_count_as_one(integration):
    two = DEVICES + [{"seriale": "S2", "nome": "Second", "type": "TMEC"}]
    entity, client = heater(integration, total=400, devices=two)

    refused(entity.async_set_operation_mode("auto"))
    assert client.sent == []


# ------------------------------------------------------------------ 2. hourly probe at the hard lock


def locked(coordinator, client):
    """Fill the log to the hard lock and let one poll notice it."""
    fill(client, 400)
    poll(coordinator)


def test_a_locked_poll_does_not_probe_at_once(integration, ha):
    coordinator, client, session, store = build(integration, ha, status=[reading()])
    locked(coordinator, client)

    assert session.asked == []
    assert coordinator._next_probe is not None
    assert coordinator._next_probe - time.time() == pytest.approx(3600, abs=5)


def test_one_status_probe_per_hour_goes_out_while_hard_locked(integration, ha):
    coordinator, client, session, store = build(
        integration, ha, status=[reading("17"), reading("17"), reading("65")], devices=TWO
    )
    poll(coordinator)  # a real reading of both heaters first
    locked(coordinator, client)
    session.asked.clear()
    coordinator._next_probe = time.time() - 1

    poll(coordinator)

    assert session.asked == ["status"]  # one heater, status only
    assert client.request_counts()["total"] == 401  # the probe is counted
    assert client.request_counts()["command"] == 0
    assert coordinator.data["S1"]["Cmd"] == "65"  # the probed reading is shown
    assert coordinator.data["S2"]["Cmd"] == "17"  # the other keeps its last reading
    assert coordinator.update_interval.total_seconds() >= coordinator._hard_lock_pause()  # still paused, not back to normal

    poll(coordinator)  # the next probe is an hour away
    assert session.asked == ["status"]


def test_a_probe_that_hits_the_daily_limit_keeps_the_hourly_backoff(integration, ha):
    from test_coordinator import DAILY

    coordinator, client, session, store = build(integration, ha, status=[reading(), DAILY])
    poll(coordinator)
    locked(coordinator, client)
    coordinator._next_probe = time.time() - 1

    poll(coordinator)

    assert coordinator.rate_limited is True
    assert coordinator.update_interval.total_seconds() == 3600


def test_the_probe_clock_resets_once_polling_resumes(integration, ha):
    coordinator, client, session, store = build(integration, ha, status=[reading(), reading()])
    poll(coordinator)
    locked(coordinator, client)
    assert coordinator._next_probe is not None

    fill(client, 100)
    poll(coordinator)

    assert coordinator._next_probe is None


# ------------------------------------------------------------------ 3. clock jumps


def test_entries_from_the_future_are_clamped_to_now_not_dropped(api):
    now = time.time()
    client = client_with(api, Session())

    client.load_log({"sent": [[now + 3600, "status"], [now + 10 * DAY, "command"], [now - 5, "status"]]}
                    )

    assert client.request_counts()["total"] == 3
    assert max(stamp for stamp, _ in client._sent) <= time.time()


def test_a_clock_that_ran_backwards_never_unsorts_the_log(api):
    now = time.time()
    client = client_with(api, Session(status=[Reply(200, {"result": {"T_Avg": "50"}})]))
    client._sent.append((now + 500, "status"))

    client.get_status("serial")

    stamps = [stamp for stamp, _ in client._sent]
    assert stamps == sorted(stamps)


# ------------------------------------------------------------------ 4. a bad store never fails setup


class BrokenStore(_Store):
    async def async_load(self):
        raise RuntimeError("storage unreadable")


def test_an_unreadable_request_log_store_starts_with_an_empty_log(integration, ha, caplog):
    client = client_with(load_full("api"), Session())

    asyncio.run(integration.async_restore_request_log(BrokenStore(None, 1, "key"), client))

    assert client.request_counts()["total"] == 0
    assert "request log" in caplog.text.lower()


# ------------------------------------------------------------------ 5. flow requests are counted


class FlowHass:
    async def async_add_executor_job(self, func, *args):
        return func(*args)


class FlowSession(Session):
    def close(self) -> None:
        pass


def flow_client(config_flow, monkeypatch, session):
    from conftest import load

    api = load("api")

    def make(email, password, device_uuid, app_version):
        client = api.ThermowattClient(email, password, device_uuid, app_version)
        client.session = session
        return client

    monkeypatch.setattr(config_flow, "ThermowattClient", make)


def test_login_and_user_info_of_a_flow_are_counted_in_the_entry_log(config_flow, api, monkeypatch):
    session = FlowSession(
        login=[Reply(200, TOKENS)], **{"user-info": [Reply(200, {"result": {"termostati": [{"seriale": "S1"}]}})]}
    )
    flow_client(config_flow, monkeypatch, session)
    entry_client = client_with(api, Session())
    saves = []
    entry_client.on_request = lambda: saves.append(1)
    serials: list[str] = []

    asyncio.run(
        config_flow._login(FlowHass(), "a@b.invalid", "pw", "3.16", "install", serials, count_in=entry_client)
    )

    assert serials == ["S1"]
    counts = entry_client.request_counts()
    assert (counts["login"], counts["device_list"], counts["total"]) == (1, 1, 2)
    assert saves  # the entry's log is saved


def test_a_rejected_login_is_counted_too(config_flow, api, monkeypatch):
    flow_client(config_flow, monkeypatch, FlowSession(login=[Reply(401)]))
    entry_client = client_with(api, Session())

    with pytest.raises(api.ThermowattAuthError):
        asyncio.run(config_flow._login(FlowHass(), "a@b.invalid", "pw", "3.16", "install", count_in=entry_client))

    assert entry_client.request_counts()["login"] == 1


def test_a_flow_without_a_running_entry_still_works(config_flow, monkeypatch):
    flow_client(config_flow, monkeypatch, FlowSession(login=[Reply(200, TOKENS)]))

    tokens = asyncio.run(config_flow._login(FlowHass(), "a@b.invalid", "pw", "3.16", "install"))

    assert set(tokens.values()) == {"new-access", "new-refresh"}


def test_the_entry_client_is_the_loaded_coordinators(config_flow):
    from types import SimpleNamespace

    client = object()
    hass = SimpleNamespace(data={"thermowatt_smart": {"E1": SimpleNamespace(client=client)}})

    assert config_flow._entry_client(hass, SimpleNamespace(entry_id="E1")) is client
    assert config_flow._entry_client(hass, SimpleNamespace(entry_id="E2")) is None
    assert config_flow._entry_client(SimpleNamespace(data={}), SimpleNamespace(entry_id="E1")) is None


# ------------------------------------------------------------------ 6. reserve and re-check


def test_the_poll_reserves_one_request_per_heater_and_one_for_a_token_renewal(integration, ha):
    # Three heaters at 397: 397 + 3 polls + 1 renewal = 401 would pass the limit.
    coordinator, client, session, store = build(
        integration, ha, status=[reading(), reading(), reading()], devices=THREE
    )
    fill(client, 397)

    poll(coordinator)

    assert session.asked == []


def test_the_poll_goes_ahead_when_the_reserve_still_fits(integration, ha):
    coordinator, client, session, store = build(
        integration, ha, status=[reading(), reading(), reading()], devices=THREE
    )
    fill(client, 396)  # 396 + 3 + 1 = 400

    poll(coordinator)

    assert session.asked == ["status", "status", "status"]
    assert client.request_counts()["total"] <= 400


def test_a_single_heater_is_paused_one_request_early(integration, ha):
    coordinator, client, session, store = build(integration, ha, status=[reading()])
    fill(client, 399)

    poll(coordinator)

    assert session.asked == []


def test_the_pause_waits_until_the_reserve_fits(integration, ha):
    # Three heaters need room for 4: below 397 entries. 399 entries need three to age out.
    coordinator, client, session, store = build(integration, ha, devices=THREE)
    now = time.time()
    client._sent.clear()
    client._sent.extend(
        [(now - DAY + 100, "status"), (now - DAY + 200, "status"), (now - DAY + 300, "status")]
        + [(now - 10 - i * 0.001, "status") for i in range(396)]
    )

    poll(coordinator)

    # 399 entries, the third oldest ages out in 300 s (plus the margin).
    assert 300 <= coordinator.update_interval.total_seconds() <= 320


class RacingClient(Client):
    """The count rises between the entity's first check and the send (a parallel command)."""

    def __init__(self, counts) -> None:
        super().__init__()
        self.counts = list(counts)

    def request_counts(self) -> dict[str, int]:
        return {"total": self.counts.pop(0) if len(self.counts) > 1 else self.counts[0]}


def test_a_command_rechecks_the_limit_right_before_sending(integration):
    entity, _ = heater(integration)
    racing = RacingClient([399, 400])
    entity.coordinator.client = racing

    error = refused(entity.async_set_operation_mode("auto"))

    assert racing.sent == []
    assert "400" in str(error)


def test_a_command_below_the_limit_is_still_sent_after_the_recheck(integration):
    entity, _ = heater(integration)
    racing = RacingClient([398, 399])
    entity.coordinator.client = racing

    asyncio.run(entity.async_set_operation_mode("auto"))

    assert racing.sent == [("mode", SERIAL, "auto", 55)]


# ------------------------------------------------------------------ 7. renewals, retries and logins are counted


READING = {"result": {"T_Avg": "50"}}


def test_an_early_token_renewal_is_counted(api):
    session = Session(status=[Reply(200, READING)], refresh=[Reply(200, TOKENS)])
    client = client_with(api, session)
    client._access_token = expiring_token(30)

    client.get_status("serial")

    assert session.asked == ["refresh", "status"]
    counts = client.request_counts()
    assert (counts["token_renewal"], counts["status"], counts["total"]) == (1, 1, 2)


def test_a_401_refresh_and_retry_are_all_counted(api):
    session = Session(status=[Reply(401), Reply(200, READING)], refresh=[Reply(200, TOKENS)])
    client = client_with(api, session)

    client.get_status("serial")

    assert session.asked == ["status", "refresh", "status"]
    counts = client.request_counts()
    assert (counts["status"], counts["token_renewal"], counts["total"]) == (2, 1, 3)


def test_a_password_login_is_counted(api):
    session = Session(login=[Reply(200, TOKENS)])
    client = api.ThermowattClient("user@example.invalid", "pw", "install", "3.16")
    client.session = session

    client.login()

    counts = client.request_counts()
    assert (counts["login"], counts["total"]) == (1, 1)
