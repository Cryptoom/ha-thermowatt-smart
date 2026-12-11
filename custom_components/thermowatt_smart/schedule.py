"""The weekly schedule of a heater: reading, checking and building plans.

Pure logic with no Home Assistant imports, so it can be tested on its own.

Wire format (measured against the app, GET and POST /auto/raw-temperatures):
Time_prg plus DayPrg_0 to DayPrg_6. That DayPrg_0 is Monday and DayPrg_6 Sunday
is an assumption (the order the cloud uses for Time_prg), not yet verified in
the app, like the README says. A day is 48 digits: 24 hours, hour 0 first, two
digits per hour, each pair being that hour's target temperature in degrees
Celsius ("30" or "60"). The resolution is one hour.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import datetime as dt
import re
from typing import Any

from .const import MAX_HOLIDAY_DAYS, MAX_TEMP, MIN_TEMP

DAY_KEYS = tuple(f"DayPrg_{index}" for index in range(7))
DAY_NAMES = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
HOURS = 24
# The lowest value a plan hour may hold: the heater's frost protection level.
# A plan read from the heater is accepted down to here even if /status gives a
# higher T_set_min, so a plan with frost hours is not rejected forever.
PLAN_MIN = 16
PLAN_MAX = 99  # two digits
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
        if any(not PLAN_MIN <= int(day[index : index + 2]) <= PLAN_MAX for index in range(0, 48, 2)):
            raise SchedulePlanError(f"{key} holds an hour outside {PLAN_MIN}-{PLAN_MAX} °C (an empty or zeroed plan?)")


@dataclass(frozen=True)
class Plan:
    """Seven days of 24 hourly target temperatures; Monday is index 0."""

    days: tuple[tuple[int, ...], ...]
    time_prg: str = "0"
    # Hours below this are frost hours: shown, but never the base temperature,
    # and a plan that holds one is not edited from here (see `has_frost_hours`).
    floor: int = 0

    @property
    def has_frost_hours(self) -> bool:
        """True if any hour is below the heater's minimum temperature (a plan made in the app)."""
        return any(value < self.floor for day in self.days for value in day)

    @property
    def base_temperature(self) -> int:
        """The lowest value in the plan outside frost hours: what the heater holds outside its heating windows."""
        regular = [value for day in self.days for value in day if value >= self.floor]
        return min(regular) if regular else min(min(day) for day in self.days)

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
    floor = t_min
    t_min = min(t_min, PLAN_MIN)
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
    return Plan(tuple(days), time_prg, floor)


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
    parse_failures: int = 0  # reads in a row that returned a plan that is not valid (reset by a good one)
    pending_hold: int | None = None  # a hold temperature that went out while its plan write failed
    written: Plan | None = None  # the plan written last, until a read shows it (kept across restarts)

    @property
    def confirmed(self) -> bool:
        """False from a write until a read returns the written plan (or while a read shows another)."""
        return self.written is None and not self.mismatch


def retry_delay(failures: int, base: int, cap: int) -> int:
    """Seconds until the next read after `failures` invalid plans in a row: base, then doubling up to cap."""
    return min(base * 2 ** min(max(failures - 1, 0), 16), cap)


class HolidayError(ValueError):
    """The holiday end date is not usable."""


def resolve_holiday_end(
    value: Any,
    today: dt.date,
    max_days: int = MAX_HOLIDAY_DAYS,
    to_local: Callable[[dt.datetime], dt.datetime] | None = None,
) -> dt.date:
    """The date a holiday ends, from a date, a datetime or an ISO string; HolidayError otherwise.

    The cloud takes whole days, so a time of day is dropped. The end must be
    after `today` (a holiday that ends today is no holiday) and at most
    `max_days` ahead, so a typo like the wrong year cannot park the heater.
    A datetime with a time zone is first converted with `to_local` (Home
    Assistant's zone), so 23:00 UTC is the next day for a user in Cyprus.
    """
    if isinstance(value, str) and len(value.strip()) != 10:
        try:
            value = dt.datetime.fromisoformat(value.strip())
        except ValueError as err:
            raise HolidayError(f"{value!r} is not a date (use YYYY-MM-DD)") from err
    if isinstance(value, dt.datetime):
        if value.tzinfo is not None and to_local is not None:
            value = to_local(value)
        end = value.date()
    elif isinstance(value, dt.date):
        end = value
    elif isinstance(value, str):
        text = value.strip()
        try:
            end = dt.date.fromisoformat(text)
        except ValueError as err:
            raise HolidayError(f"{value!r} is not a date (use YYYY-MM-DD)") from err
    else:
        raise HolidayError(f"{value!r} is not a date (use YYYY-MM-DD)")
    if end <= today:
        raise HolidayError(f"The holiday must end after today ({today.isoformat()}), not on {end.isoformat()}")
    if end > today + dt.timedelta(days=max_days):
        raise HolidayError(f"The holiday can last at most {max_days} days (until {(today + dt.timedelta(days=max_days)).isoformat()})")
    return end


# ------------------------------------------------------------------ comfort windows

_WINDOW_PATTERN = re.compile(r"\s*([0-9]{1,2}):([0-9]{2})\s*-\s*([0-9]{1,2}):([0-9]{2})\s*")
_NO_WINDOWS = {"none", "off", "-", ""}


def parse_windows(value: Any) -> list[tuple[int, int]]:
    """Heating windows as (start hour, end hour) pairs, from "06:00-10:00, 18:00-24:00" or a list of them.

    The heater plans in whole hours, so every time must be on the hour; the
    end may be 24:00. "none" (or an empty list) means no window that day.
    Windows may not overlap; touching ones are fine. SchedulePlanError otherwise.
    """
    if value is None:
        raise SchedulePlanError("No windows given")
    if isinstance(value, str):
        parts = [part for part in re.split(r"[,;]", value) if part.strip()]
        if value.strip().lower() in _NO_WINDOWS:
            return []
    elif isinstance(value, (list, tuple)):
        parts = []
        for item in value:
            if not isinstance(item, str):
                raise SchedulePlanError(f"{item!r} is not a window like 06:00-10:00")
            parts.extend(part for part in re.split(r"[,;]", item) if part.strip())
        if len(parts) == 1 and parts[0].strip().lower() in _NO_WINDOWS:
            return []
    else:
        raise SchedulePlanError(f"{value!r} is not a list of windows like 06:00-10:00")
    windows: list[tuple[int, int]] = []
    for part in parts:
        if part.strip().lower() in _NO_WINDOWS:
            raise SchedulePlanError("'none' can't be combined with other windows")
        match = _WINDOW_PATTERN.fullmatch(part)
        if match is None:
            raise SchedulePlanError(f"{part.strip()!r} is not a window like 06:00-10:00")
        start_h, start_m, end_h, end_m = (int(group) for group in match.groups())
        if start_m or end_m:
            raise SchedulePlanError(
                f"{part.strip()!r}: the heater plans in whole hours, so use times on the hour (06:00-10:00)"
            )
        if not 0 <= start_h <= 23 or not 1 <= end_h <= 24:
            raise SchedulePlanError(f"{part.strip()!r}: hours run from 00:00 to 24:00")
        if start_h >= end_h:
            raise SchedulePlanError(
                f"{part.strip()!r}: a window must end after it starts (split one that crosses midnight "
                "into 22:00-24:00 on one day and 00:00-02:00 on the next)"
            )
        windows.append((start_h, end_h))
    windows.sort()
    for (_, earlier_end), (later_start, _) in zip(windows, windows[1:]):
        if later_start < earlier_end:
            raise SchedulePlanError("Windows of one day must not overlap")
    return windows


def windows_to_hours(windows: list[tuple[int, int]], base: int, temperature: int) -> tuple[int, ...]:
    """One day as 24 hourly temperatures: `temperature` inside the windows, `base` elsewhere."""
    hours = [base] * HOURS
    for start, end in windows:
        for hour in range(start, end):
            hours[hour] = temperature
    return tuple(hours)


def hours_to_windows(hours: tuple[int, ...], base: int) -> list[tuple[int, int, int]]:
    """The runs of hours above `base` as (start, end, temperature); equal neighbours form one run."""
    runs: list[tuple[int, int, int]] = []
    start = 0
    while start < HOURS:
        value = hours[start]
        end = start + 1
        while end < HOURS and hours[end] == value:
            end += 1
        if value > base:
            runs.append((start, end, value))
        start = end
    return runs


def format_windows(runs: list[tuple[int, int, int]], comfort: int | None) -> str:
    """"06:00-10:00, 18:00-24:00"; a window below the plan's highest level gets " @55"."""
    if not runs:
        return "none"
    return ", ".join(
        f"{start:02d}:00-{end:02d}:00" + ("" if temp == comfort else f" @{temp}") for start, end, temp in runs
    )


def describe_plan(plan: Plan) -> dict[str, Any]:
    """The plan as readable attributes: per weekday its heating windows, plus the two levels."""
    base, comfort = plan.base_temperature, plan.comfort_temperature
    described: dict[str, Any] = {
        "base_temperature": base,
        "comfort_temperature": comfort,
        "time_prg": plan.time_prg,
        "editable": not plan.has_frost_hours,
    }
    if plan.has_frost_hours:
        described["edit_note"] = (
            f"The plan holds frost hours below {plan.floor} °C; change it in the Thermowatt app, "
            "set_schedule will not write it"
        )
    for index, name in enumerate(DAY_NAMES):
        described[name] = format_windows(hours_to_windows(plan.days[index], base), comfort)
    described["hourly"] = {name: list(plan.days[index]) for index, name in enumerate(DAY_NAMES)}
    return described


def check_temperature(value: int, name: str, t_min: int, t_max: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not t_min <= value <= t_max:
        raise SchedulePlanError(f"{name} must be a whole number from {t_min} to {t_max} °C")
    return value


def _lift_levels_under_the_hold(
    rows: list[list[int]],
    days: dict[int, list[tuple[int, int]]],
    old_base: int,
    new_base: int,
    window_temperature: int | None,
    t_min: int,
    t_max: int,
) -> bool:
    """Keep the heating windows above a raised hold temperature, or refuse; True if hours were moved up.

    A new hold at or above a level that windows on the days left as they are
    still use would turn the plan upside down (the "hold" would be the hottest
    value, and the windows colder than the rest). That is refused unless the
    same call gives a `window_temperature` above the new hold: those hours are
    then moved up to it.
    """
    low_levels = {
        value
        for index, row in enumerate(rows)
        if index not in days
        for value in row
        if old_base < value <= new_base
    }
    if not low_levels:
        return False
    if window_temperature is None or window_temperature <= new_base:
        raise SchedulePlanError(
            f"tcomfort ({new_base} °C) must stay below the plan's heating level "
            f"({max(low_levels)} °C): lower it, or give a window_temperature above it"
        )
    check_temperature(window_temperature, "window_temperature", t_min, t_max)
    for index, row in enumerate(rows):
        if index not in days:
            row[:] = [window_temperature if value in low_levels else value for value in row]
    return True


def apply_changes(
    plan: Plan,
    days: dict[int, list[tuple[int, int]]],
    window_temperature: int | None = None,
    tcomfort: int | None = None,
    t_min: int = MIN_TEMP,
    t_max: int = MAX_TEMP,
) -> Plan:
    """A new plan: the given weekdays replaced by their windows, and the hold temperature moved.

    `days` maps weekday index (Monday 0) to windows; an empty list clears the
    day to the hold temperature. A new `tcomfort` moves every hour that held
    the old hold temperature on all days, as the app does when it saves
    Tcomfort. Window hours get `window_temperature`, by default the plan's
    highest level; a flat plan has none and needs one. Other days stay as read.
    """
    old_base = plan.base_temperature
    new_base = old_base if tcomfort is None else check_temperature(tcomfort, "tcomfort", t_min, t_max)
    rows = [list(day) for day in plan.days]
    lifted = False
    if new_base != old_base:
        # Before the hold hours move, so the levels compared are the plan's own.
        lifted = _lift_levels_under_the_hold(rows, days, old_base, new_base, window_temperature, t_min, t_max)
        rows = [[new_base if value == old_base else value for value in row] for row in rows]
    if window_temperature is not None and not days and not lifted:
        raise SchedulePlanError(
            "window_temperature changes nothing here: give weekdays, or a tcomfort that reaches "
            "the plan's heating level"
        )
    if days:
        temperature = window_temperature if window_temperature is not None else plan.comfort_temperature
        if temperature is None:
            raise SchedulePlanError(
                "The plan has no heating level above its hold temperature yet; give window_temperature"
            )
        check_temperature(temperature, "window_temperature", t_min, t_max)
        if temperature <= new_base:
            raise SchedulePlanError(
                f"window_temperature ({temperature} °C) must be above the hold temperature ({new_base} °C)"
            )
        for index, windows in days.items():
            if not 0 <= index < 7:
                raise SchedulePlanError(f"{index} is not a weekday")
            rows[index] = list(windows_to_hours(windows, new_base, temperature))
    return Plan(tuple(tuple(row) for row in rows), plan.time_prg, plan.floor)


@dataclass(frozen=True)
class ScheduleRequest:
    """One set_schedule call, as held back until the command spacing ends."""

    days: dict[int, list[tuple[int, int]]]
    window_temperature: int | None = None
    tcomfort: int | None = None


def apply_requests(
    plan: Plan, requests: tuple[ScheduleRequest, ...], t_min: int = MIN_TEMP, t_max: int = MAX_TEMP
) -> Plan:
    """The plan after several held calls, applied one after another in the order they were made.

    A weekday given again replaces the earlier windows, the other days stay,
    and each call keeps its own window_temperature (it belongs to the days of
    that call). Raises SchedulePlanError exactly where the call itself would.
    """
    for request in requests:
        plan = apply_changes(plan, request.days, request.window_temperature, request.tcomfort, t_min, t_max)
    return plan


def in_comfort_window(plan: Plan, local_now: dt.datetime) -> bool:
    """True while the plan holds this hour above its base (hold) temperature."""
    return plan.days[local_now.weekday()][local_now.hour] > plan.base_temperature
