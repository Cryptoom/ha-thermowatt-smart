"""Water heater platform for Thermowatt Smart."""
from __future__ import annotations

import datetime
from typing import Any

import voluptuous as vol
from homeassistant.components.water_heater import (
    WaterHeaterEntity,
    WaterHeaterEntityFeature,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_TEMPERATURE, UnitOfTemperature
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_platform
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util import dt as dt_util

from . import ThermowattCoordinator
from .api import ThermowattApiError, ThermowattUncertainError
from .commands import DeferredCommand
from .const import (
    CMD_FAMILIES,
    CMD_ON_BIT,
    CONF_MAX_SETPOINT,
    DOMAIN,
    MAX_TEMP,
    MIN_TEMP,
    OPERATION_MODES,
)
from .entity import ThermowattEntity, as_float, as_int, decode_mode
from .schedule import (
    DAY_NAMES,
    HolidayError,
    SchedulePlanError,
    ScheduleRequest,
    apply_changes,
    check_temperature,
    limits_from_status,
    parse_windows,
    resolve_holiday_end,
)

# Mode -> Cmd value with the on bit set (the inverse of decode_mode).
MODE_CMD = {mode: family | CMD_ON_BIT for family, mode in CMD_FAMILIES.items()}


# Extra /status fields shown as attributes. Meanings confirmed against the
# app where noted; the others are best guesses from observed values.
EXTRA_ATTRIBUTES = {
    # What the heater is aiming for right now (confirmed): the setpoint in
    # manual; in auto, the schedule temperature inside scheduled hours and
    # "T comfort auto" (e.g. 20) outside them.
    "desired_temperature": "T_dsrd",
    # The temperature manual mode uses (confirmed: changes with /manual).
    "manual_setpoint": "T_SetPoint",
    # The schedule's temperature for its scheduled hours in auto (its
    # highest value; confirmed against /auto/raw-temperatures).
    "scheduled_temperature": "Tmsch",
    "boost_temperature": "TBoost",
    "time_remaining": "TimeRemaining",
    "frost_protection_temperature": "T_set_off",
    "demand_response_status": "Drm_status",
}


SERVICE_SET_SCHEDULE = "set_schedule"
# Per weekday: windows like "06:00-10:00, 18:00-24:00" as one string or a list, or "none".
_WINDOWS = vol.Any(str, [str])


def _whole_degrees(value: Any) -> int:
    """A whole number of degrees; 55.5 or "55.5" is refused, not cut down to 55."""
    if isinstance(value, bool):
        raise vol.Invalid("must be a whole number of degrees")
    try:
        number = float(value)
    except (TypeError, ValueError) as err:
        raise vol.Invalid("must be a whole number of degrees") from err
    if not number.is_integer():
        raise vol.Invalid("must be a whole number of degrees")
    return int(number)


# The same range the service's selector in services.yaml offers (20 to 70);
# the heater's own limits from /status are checked on top of it.
_WHOLE_DEGREES = vol.All(_whole_degrees, vol.Range(min=MIN_TEMP, max=MAX_TEMP))
SET_SCHEDULE_SCHEMA = {
    **{vol.Optional(name): _WINDOWS for name in DAY_NAMES},
    vol.Optional("window_temperature"): _WHOLE_DEGREES,
    vol.Optional("tcomfort"): _WHOLE_DEGREES,
}
SERVICE_SET_HOLIDAY = "set_holiday"
# A date, a datetime or an ISO string: what the date and datetime selectors and
# YAML give. A time of day is dropped (the cloud takes whole days).
SET_HOLIDAY_SCHEMA = {vol.Required("end"): vol.Any(datetime.datetime, datetime.date, str)}


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coordinator: ThermowattCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(ThermowattWaterHeater(coordinator, serial) for serial in coordinator.devices)
    platform = entity_platform.async_get_current_platform()
    platform.async_register_entity_service(SERVICE_SET_HOLIDAY, SET_HOLIDAY_SCHEMA, "async_set_holiday")
    platform.async_register_entity_service(SERVICE_SET_SCHEDULE, SET_SCHEDULE_SCHEMA, "async_set_schedule")


# Home Assistant 2026.11 renamed the water heater temperature properties to
# native_* and deprecated the old names (removed in 2027.11). Older versions
# only read the old names, so on those we add them as aliases. Defining the
# old names on 2026.11+ is what triggers the deprecation warning, so the
# aliases are only mixed in when the base class has no native_* support.
NATIVE_TEMPERATURES = hasattr(WaterHeaterEntity, "native_current_temperature")


class _LegacyTemperatureNames:
    """Old property names for Home Assistant < 2026.11."""

    @property
    def temperature_unit(self) -> str:
        return self.native_temperature_unit

    @property
    def current_temperature(self) -> float | None:
        return self.native_current_temperature

    @property
    def target_temperature(self) -> float | None:
        return self.native_target_temperature


_COMPAT_BASES: tuple[type, ...] = () if NATIVE_TEMPERATURES else (_LegacyTemperatureNames,)


class ThermowattWaterHeater(*_COMPAT_BASES, ThermowattEntity, WaterHeaterEntity):
    """The heater itself: water temperature, mode, and the manual setpoint."""

    _attr_name = None  # takes the device name
    # Names for all five modes (translations/en.json). HA only translates its
    # own modes (off, eco); without this manual/auto/holiday show raw.
    _attr_translation_key = "heater"
    _attr_operation_list = OPERATION_MODES

    def __init__(self, coordinator: ThermowattCoordinator, serial: str) -> None:
        super().__init__(coordinator, serial, key=None)
        # Kept from earlier versions so existing entities keep their history.
        self._attr_unique_id = f"thermowatt_{serial}"
        # The heater's own manual setpoint from the reading setup already
        # fetched; None if it hasn't reported one (never a guessed value).
        self._manual_setpoint: int | None = as_int(self.status.get("T_SetPoint"))

    @property
    def native_temperature_unit(self) -> str:
        return UnitOfTemperature.CELSIUS

    @property
    def min_temp(self) -> float:
        """The heater reports its own limits; fall back if it doesn't."""
        return as_int(self.status.get("T_set_min")) or MIN_TEMP

    @property
    def _setpoint_cap(self) -> int | None:
        """The user's own limit for manual setpoints sent from here, if set."""
        return as_int(self.coordinator.config_entry.options.get(CONF_MAX_SETPOINT))

    @property
    def max_temp(self) -> float:
        heater_max = as_int(self.status.get("T_set_max")) or MAX_TEMP
        cap = self._setpoint_cap
        if cap is None:
            return heater_max
        # Never below the minimum, or the temperature control has no range.
        return max(self.min_temp, min(heater_max, cap))

    @property
    def native_current_temperature(self) -> float | None:
        return as_float(self.status.get("T_Avg"))

    @property
    def native_target_temperature(self) -> float | None:
        """What the heater is aiming for now, in every mode (T_dsrd).

        In auto that follows the schedule, so it can differ from the manual
        setpoint. Falls back to T_SetPoint if the heater doesn't report it.
        """
        desired = as_float(self.status.get("T_dsrd"))
        return desired if desired is not None else as_float(self.status.get("T_SetPoint"))

    @property
    def supported_features(self) -> WaterHeaterEntityFeature:
        """Offer the temperature control only in manual mode.

        The API sets the temperature through /manual, which also switches the
        heater to manual. Hiding the control in other modes stops Home
        Assistant from quietly taking the heater off its schedule.
        """
        features = WaterHeaterEntityFeature.OPERATION_MODE
        if self.current_operation == "manual":
            features |= WaterHeaterEntityFeature.TARGET_TEMPERATURE
        return features

    @property
    def current_operation(self) -> str | None:
        return decode_mode(self.status.get("Cmd"))

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attributes: dict[str, Any] = {
            name: as_float(self.status.get(field))
            for name, field in EXTRA_ATTRIBUTES.items()
            if self.status.get(field) is not None
        }
        # The cloud doesn't report where a holiday ends: this is the date sent
        # from here, shown while the heater is on holiday and it hasn't passed.
        if self.current_operation == "holiday" and (end := self.coordinator.holiday_end_for(self._serial)):
            attributes["holiday_until"] = end.isoformat()
        # Write commands held back by the 30 minute command spacing (see the README).
        kinds, until = self.coordinator.deferred_state(self._serial)
        attributes["deferred_commands"] = kinds
        attributes["deferred_until"] = dt_util.utc_from_timestamp(until).isoformat() if until is not None else None
        return attributes

    @callback
    def _handle_coordinator_update(self) -> None:
        # Remember the last real setpoint so switching back to "manual"
        # restores it. Done here rather than in a property getter.
        setpoint = as_int(self.status.get("T_SetPoint"))
        if setpoint is not None:
            self._manual_setpoint = setpoint
        super()._handle_coordinator_update()

    async def _async_send(
        self,
        kind: str,
        command: str,
        func,
        *args,
        changes: dict[str, str] | None = None,
        after_send=None,
    ) -> bool:
        """Send one write command ("temperature" or the mode name), or hold it; True if it went out now.

        `kind` ("mode", "setpoint", "holiday") is what a held command is
        replaced by. A command that comes after the group window of the open
        switching event but before the spacing has ended is held and sent by
        the coordinator when it ends; `changes` is what the heater shows
        meanwhile and `after_send` runs once it really went out.
        """
        if self.coordinator.rate_limited:
            # Don't spend more of an exhausted quota; nothing is queued.
            raise HomeAssistantError(
                "Thermowatt is rate limiting this account; commands are paused "
                "until a status poll succeeds again. Try later or use the app."
            )
        # Warn level sends everything; at the soft lock only auto and off go
        # out, at the hard lock nothing (see quota.py).
        if (refusal := self.coordinator.command_refusal(command)) is not None:
            raise HomeAssistantError(refusal)
        changes = changes or {}
        if (until := self.coordinator.command_slot(self._serial)) is not None:
            self.coordinator.async_defer_command(
                self._serial, kind, DeferredCommand(command, func, args, changes, after_send), until
            )
            self._async_show_deferred(changes)
            return False
        event_before = self.coordinator.claim_event(self._serial)
        sent = unclear = False
        try:
            # Checked once more in the worker, under a lock, right before the
            # request: a parallel command may have used the last free one.
            refusal = await self.hass.async_add_executor_job(
                self.coordinator.send_command, command, func, *args
            )
            sent = refusal is None
        except ThermowattApiError as err:
            # No answer, a 5xx or an unreadable reply: the heater may have switched, so the event stays open.
            unclear = isinstance(err, ThermowattUncertainError)
            raise HomeAssistantError(f"Thermowatt command failed: {err}") from err
        finally:
            if not sent and not unclear:
                self.coordinator.release_event(self._serial, event_before)
            # The command spent a request, maybe the one that crosses a limit.
            self.coordinator.async_update_quota_state()
        if refusal is not None:
            raise HomeAssistantError(refusal)
        self.coordinator.async_dropped_notice_clear()
        if after_send is not None:
            after_send()
        if changes:
            self._async_show_commanded(changes)
        # No status poll here: right after a command the cloud still reports
        # the old state. The coordinator confirms it with one poll later.
        return True

    @callback
    def _async_show_deferred(self, changes: dict[str, str]) -> None:
        """Show a held command as if it were sent; the coordinator keeps it on screen until it goes out."""
        status = self.status
        if status and changes:
            status.update(changes)
        self.async_write_ha_state()

    @callback
    def _async_show_commanded(self, changes: dict[str, str]) -> None:
        """Show an accepted command now instead of after the next poll.

        Patches this heater's last /status in place (values as strings, like
        the API). The next poll replaces it with what the heater reports, so
        a command the heater didn't apply is corrected then (at the latest
        by the confirm poll the coordinator schedules).
        """
        status = self.status
        if not status:
            return
        status.update(changes)
        # The heater reports commands late: hold this display until one
        # confirm poll, so an early stale reading doesn't flip it back.
        self.coordinator.async_expect_command(self._serial, changes)
        self.async_write_ha_state()

    async def async_set_temperature(self, **kwargs: Any) -> None:
        temp = round(float(kwargs[ATTR_TEMPERATURE]))
        previous = self._manual_setpoint
        if self.current_operation != "manual":
            # Automations and scripts can still call the service directly.
            raise ServiceValidationError(
                "The temperature can only be set in manual mode: setting it "
                "switches the heater to manual. Switch to manual first."
            )
        if not self.min_temp <= temp <= self.max_temp:
            raise ServiceValidationError(
                f"{temp} °C is outside this heater's range "
                f"({self.min_temp:g}-{self.max_temp:g} °C)"
            )
        self._manual_setpoint = temp
        try:
            await self._async_send(
                "setpoint", "temperature", self.coordinator.client.set_temperature, self._serial, temp,
                changes={"Cmd": str(MODE_CMD["manual"]), "T_SetPoint": str(temp), "T_dsrd": str(temp)},
            )
        except HomeAssistantError:
            self._manual_setpoint = previous
            raise

    async def async_set_operation_mode(self, operation_mode: str) -> None:
        setpoint = self._manual_setpoint
        if operation_mode == "manual" and setpoint is None:
            # Manual needs a temperature; don't send a made-up one.
            raise ServiceValidationError(
                "The heater hasn't reported its manual setpoint yet, so manual "
                "mode can't be chosen here. Wait for the next status update or "
                "switch to manual in the app."
            )
        if operation_mode == "manual" and self._setpoint_cap is not None:
            # The heater's last manual setpoint may have been set higher in
            # the app; the cap applies to whatever is sent from here.
            setpoint = min(setpoint, int(self.max_temp))
        if operation_mode == "manual":
            changes = {"Cmd": str(MODE_CMD["manual"]), "T_SetPoint": str(setpoint), "T_dsrd": str(setpoint)}
        elif operation_mode in MODE_CMD:
            # The target in eco/auto/holiday comes from the heater; leave it
            # until the next poll.
            changes = {"Cmd": str(MODE_CMD[operation_mode])}
        else:
            # Off = the current family with the on bit cleared. If the current
            # Cmd is unknown, don't guess; the next poll shows it.
            cmd = as_int(self.status.get("Cmd"))
            changes = {"Cmd": str(cmd & ~CMD_ON_BIT)} if cmd is not None and (cmd & ~CMD_ON_BIT) in CMD_FAMILIES else {}

        def sent() -> None:
            if operation_mode == "holiday":
                self.coordinator.holiday_until[self._serial] = self.coordinator.default_holiday_end()
            else:
                self.coordinator.holiday_until.pop(self._serial, None)

        await self._async_send(
            "mode", operation_mode, self.coordinator.client.set_mode, self._serial, operation_mode, setpoint,
            changes=changes, after_send=sent,
        )

    async def async_set_holiday(self, end: Any) -> None:
        """Holiday until a date (service `thermowatt_smart.set_holiday`).

        Goes through the same quota guard as the mode picker: it is refused at
        the soft and the hard lock. The heater returns to its schedule itself
        after the end date; "auto" ends it early.
        """
        try:
            end_date = resolve_holiday_end(
                end, self.coordinator.client.today(), to_local=dt_util.as_local
            )
        except HolidayError as err:
            raise ServiceValidationError(str(err)) from err

        def sent() -> None:
            self.coordinator.holiday_until[self._serial] = end_date

        await self._async_send(
            "holiday", "holiday", self.coordinator.client.set_holiday, self._serial, end_date,
            changes={"Cmd": str(MODE_CMD["holiday"])}, after_send=sent,
        )

    async def async_set_schedule(self, **fields: Any) -> None:
        """Change the weekly plan (service `thermowatt_smart.set_schedule`).

        Weekdays given are replaced by their heating windows (whole hours);
        the others stay as the heater has them. `tcomfort` moves the
        temperature held outside the windows, as the app's Tcomfort does.
        Everything is checked before the first request; then the plan is read,
        changed, checked again and written, and a confirm read follows. Inside
        the command spacing the call is held and written when it ends.
        """
        low, high = limits_from_status(self.status)
        try:
            days = {
                index: parse_windows(fields[name])
                for index, name in enumerate(DAY_NAMES)
                if fields.get(name) is not None
            }
            window_temperature, tcomfort = fields.get("window_temperature"), fields.get("tcomfort")
            if not days and tcomfort is None:
                raise SchedulePlanError("Give at least one weekday (monday to sunday) or tcomfort")
            for name, value in (("window_temperature", window_temperature), ("tcomfort", tcomfort)):
                if value is not None:
                    check_temperature(value, name, low, high)
        except SchedulePlanError as err:
            raise ServiceValidationError(str(err)) from err

        if (until := self.coordinator.command_slot(self._serial)) is not None:
            # Inside the command spacing: held like mode, setpoint and holiday, merged with
            # the schedule calls already held, and written when the spacing ends.
            self.coordinator.async_defer_schedule(
                self._serial, ScheduleRequest(days, window_temperature, tcomfort), until
            )
            self.async_write_ha_state()
            return

        def change(plan):
            return apply_changes(plan, days, window_temperature, tcomfort, low, high)

        # Saved through Tcomfort alone, the app sends Time_prg 0.
        await self.coordinator.async_write_plan(
            self._serial, change, tcomfort=tcomfort, time_prg=None if days else "0"
        )
