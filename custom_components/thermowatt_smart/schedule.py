"""The weekly schedule of a heater: reading, checking and building plans.

Pure logic with no Home Assistant imports, so it can be tested on its own.

Wire format (measured against the app, GET and POST /auto/raw-temperatures):
Time_prg plus DayPrg_0 (Monday) to DayPrg_6 (Sunday). A day is 48 digits: 24
hours, hour 0 first, two digits per hour, each pair being that hour's target
temperature in degrees Celsius ("30" or "60"). The resolution is one hour.
"""
from __future__ import annotations

from dataclasses import dataclass
import datetime as dt
import re
from typing import Any

from .const import MAX_HOLIDAY_DAYS, MAX_TEMP, MIN_TEMP

DAY_KEYS = tuple(f"DayPrg_{index}" for index in range(7))
DAY_NAMES = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
HOURS = 24
_DAY_PATTERN = re.compile(r"[0-9]{48}")
_TIME_PRG_PATTERN = re.compile(r"[0-9]{1,5}")


class SchedulePlanError(ValueError):
    """A plan (read or about to be written) is not a complete, valid weekly plan."""


def _as_int(value: Any) -> int | None:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def limits_from_status(status: dict[str, Any] | None) -> tuple[int, int]:
    """The heater's own temperature limits from /status; the defaults if it gave none."""
    status = status or {}
    low = _as_int(status.get("T_set_min")) or MIN_TEMP
    high = _as_int(status.get("T_set_max")) or MAX_TEMP
    return (low, high) if low <= high else (MIN_TEMP, MAX_TEMP)


def validate_payload(payload: Any) -> None:
    """Raise unless `payload` is a complete plan: Time_prg and seven days of exactly 48 digits.

    This is the guard in front of every write. A day that is missing, empty,
    47 or 49 characters long, or not all digits is never sent: an empty plan
    in the cloud would switch the heater's schedule off.
    """
    if not isinstance(payload, dict):
        raise SchedulePlanError("The schedule is not a mapping of days")
    time_prg = payload.get("Time_prg")
    if not isinstance(time_prg, str) or not _TIME_PRG_PATTERN.fullmatch(time_prg):
        raise SchedulePlanError("Time_prg is missing or not a number")
    if set(payload) != {"Time_prg", *DAY_KEYS}:
        raise SchedulePlanError("The schedule must hold exactly Time_prg and the seven days DayPrg_0 to DayPrg_6")
    for key in DAY_KEYS:
        day = payload[key]
        if not isinstance(day, str) or not _DAY_PATTERN.fullmatch(day):
            raise SchedulePlanError(f"{key} is not exactly 48 digits (24 hours of two digits)")


@dataclass(frozen=True)
class Plan:
    """Seven days of 24 hourly target temperatures; Monday is index 0."""

    days: tuple[tuple[int, ...], ...]
    time_prg: str = "0"

    @property
    def base_temperature(self) -> int:
        """The lowest value in the plan: what the heater holds outside its heating windows."""
        return min(min(day) for day in self.days)

    @property
    def comfort_temperature(self) -> int | None:
        """The highest value in the plan, or None if the whole plan is one flat temperature."""
        top = max(max(day) for day in self.days)
        return top if top > self.base_temperature else None

    def day_string(self, index: int) -> str:
        return "".join(f"{value:02d}" for value in self.days[index])

    def payload(self, time_prg: str | None = None) -> dict[str, str]:
        """The POST body for this plan (checked again by `validate_payload` before sending)."""
        body = {"Time_prg": self.time_prg if time_prg is None else time_prg}
        body.update({key: self.day_string(index) for index, key in enumerate(DAY_KEYS)})
        return body


def parse_plan(raw: Any, t_min: int = MIN_TEMP, t_max: int = MAX_TEMP) -> Plan:
    """A plan from a GET /auto/raw-temperatures result, or SchedulePlanError.

    After an offline phase the cloud has answered `success: true` with empty
    days; such a reply is not a plan and never becomes the remembered one.
    """
    if not isinstance(raw, dict) or not raw:
        raise SchedulePlanError("The heater returned no schedule")
    days: list[tuple[int, ...]] = []
    for key in DAY_KEYS:
        text = raw.get(key)
        if not isinstance(text, str) or not text:
            raise SchedulePlanError(f"The heater returned an empty schedule ({key} is missing or empty)")
        if not _DAY_PATTERN.fullmatch(text):
            raise SchedulePlanError(f"{key} is not exactly 48 digits")
        values = tuple(int(text[index : index + 2]) for index in range(0, 48, 2))
        if any(not t_min <= value <= t_max for value in values):
            raise SchedulePlanError(f"{key} holds a temperature outside {t_min}-{t_max} °C")
        days.append(values)
    time_prg = raw.get("Time_prg")
    if isinstance(time_prg, int) and not isinstance(time_prg, bool):
        time_prg = str(time_prg)
    if not isinstance(time_prg, str) or not _TIME_PRG_PATTERN.fullmatch(time_prg):
        time_prg = "0"
    return Plan(tuple(days), time_prg)


def time_prg_for(local: dt.datetime) -> str:
    """Time_prg for a save made at this local wall-clock time: minutes since Monday 00:00.

    Read off the clock face, not off elapsed time, so the hour that a
    daylight-saving change skips or repeats does not shift it.
    """
    return str(local.weekday() * 24 * 60 + local.hour * 60 + local.minute)


@dataclass
class ScheduleState:
    """What the integration knows about one heater's plan."""

    plan: Plan | None = None
    read_at: float | None = None  # epoch seconds of the last valid read or confirmed write
    stale: bool = False  # the last attempt to read it failed or returned an invalid plan
    error: str | None = None
    next_try: float = 0.0  # earliest epoch time of the next automatic read
    mismatch: bool = False  # the confirm read after a write did not show what was written


class HolidayError(ValueError):
    """The holiday end date is not usable."""


def resolve_holiday_end(value: Any, today: dt.date, max_days: int = MAX_HOLIDAY_DAYS) -> dt.date:
    """The date a holiday ends, from a date, a datetime or an ISO string; HolidayError otherwise.

    The cloud takes whole days, so a time of day is dropped. The end must be
    after `today` (a holiday that ends today is no holiday) and at most
    `max_days` ahead, so a typo like the wrong year cannot park the heater.
    """
    if isinstance(value, dt.datetime):
        end = value.date()
    elif isinstance(value, dt.date):
        end = value
    elif isinstance(value, str):
        text = value.strip()
        try:
            end = dt.date.fromisoformat(text) if len(text) == 10 else dt.datetime.fromisoformat(text).date()
        except ValueError as err:
            raise HolidayError(f"{value!r} is not a date (use YYYY-MM-DD)") from err
    else:
        raise HolidayError(f"{value!r} is not a date (use YYYY-MM-DD)")
    if end <= today:
        raise HolidayError(f"The holiday must end after today ({today.isoformat()}), not on {end.isoformat()}")
    if end > today + dt.timedelta(days=max_days):
        raise HolidayError(f"The holiday can last at most {max_days} days (until {(today + dt.timedelta(days=max_days)).isoformat()})")
    return end
