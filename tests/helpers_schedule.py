"""Shared fakes for the schedule, holiday and adaptive poll tests."""
from __future__ import annotations

import datetime as dt
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from conftest import _Store, load_full
from test_api_refresh import Reply, client_with
from test_coordinator import Entry, Hass

SERIAL = "S1"
DEVICES = [{"seriale": SERIAL, "nome": "Heater", "type": "TMEC"}]
NICOSIA = ZoneInfo("Europe/Nicosia")

# The real plan, as backed up from the heater on 10.12.2026 (GET /auto/raw-temperatures),
# digit for digit: every day 06-10 and 18-24 at 60 C, base 30 C. Two digits per hour.
REAL_PLAN = {
    "Time_prg": "0",
    "DayPrg_0": "303030303030606060603030303030303030606060606060",
    "DayPrg_1": "303030303030606060603030303030303030606060606060",
    "DayPrg_2": "303030303030606060603030303030303030606060606060",
    "DayPrg_3": "303030303030606060603030303030303030606060606060",
    "DayPrg_4": "303030303030606060603030303030303030606060606060",
    "DayPrg_5": "303030303030606060603030303030303030606060606060",
    "DayPrg_6": "303030303030606060603030303030303030606060606060",
}
DAY = REAL_PLAN["DayPrg_0"]
STATUS = {"T_Avg": "50", "Cmd": "17", "T_set_min": "20", "T_set_max": "70"}


def plan_with(**days: str) -> dict:
    """REAL_PLAN with some days replaced: plan_with(DayPrg_0="...")."""
    return {**REAL_PLAN, **days}


def day(hours: dict[int, int], base: int = 30) -> str:
    """A day string from {hour: temperature}, other hours at `base`."""
    return "".join(f"{hours.get(hour, base):02d}" for hour in range(24))


class Cloud:
    """A requests.Session stand-in: answers per (method, path) from queues, records every request."""

    def __init__(self, routes: dict | None = None) -> None:
        self.routes = {key: list(queue) for key, queue in (routes or {}).items()}
        self.requests: list[SimpleNamespace] = []

    def request(self, method, url, headers=None, json=None, data=None, **kwargs):
        path = url.split("/api/v1", 1)[1]
        self.requests.append(SimpleNamespace(method=method, path=path, json=json, headers=headers or {}))
        queue = self.routes.get((method, path))
        if not queue:
            raise AssertionError(f"unexpected request {method} {path}")
        reply = queue[0] if len(queue) == 1 else queue.pop(0)
        return reply

    @property
    def paths(self) -> list[str]:
        return [f"{r.method} {r.path}" for r in self.requests]


def ok(result=True) -> Reply:
    return Reply(200, {"success": True, "result": result})


def build(integration, cloud: Cloud, *, options=None, status=None):
    """The real coordinator on the real client, talking to `cloud`."""
    client = client_with(load_full("api"), cloud)
    coordinator = integration.ThermowattCoordinator(
        Hass(), Entry(options), client, DEVICES, _Store(None, 1, "key")
    )
    coordinator.data = {SERIAL: dict(STATUS if status is None else status)}
    coordinator._local_now = lambda: dt.datetime(2026, 12, 10, 14, 48, tzinfo=NICOSIA)  # a Thursday
    client.today = lambda: dt.date(2026, 12, 10)
    return coordinator, client


def heater(integration, cloud: Cloud, *, options=None, status=None):
    """The real water heater entity on the real coordinator, and the cloud it talks to."""
    coordinator, client = build(integration, cloud, options=options, status=status)
    entity = load_full("water_heater").ThermowattWaterHeater(coordinator, SERIAL)
    entity.hass = Hass()
    return entity, cloud


def fill(client, count: int, age: float = 10.0) -> None:
    import time

    now = time.time()
    client._sent.clear()
    client._sent.extend((now - age - i * 0.001, "status") for i in range(count))
