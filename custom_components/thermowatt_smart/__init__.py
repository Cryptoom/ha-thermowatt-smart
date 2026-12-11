"""The Thermowatt Smart integration (Thermowatt-based smart electric water heaters)."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from collections.abc import Callable
import datetime
from datetime import timedelta
import functools
import logging
import math
import threading
import time

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD, Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryNotReady,
    HomeAssistantError,
    ServiceValidationError,
)
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import (
    ThermowattApiError,
    ThermowattUncertainError,
    ThermowattAuthError,
    ThermowattClient,
    ThermowattDeviceOfflineError,
    ThermowattRateLimitError,
)
from .const import (
    CONF_ACCESS_TOKEN,
    CONF_APP_VERSION,
    CONF_DEVICE_UUID,
    CONF_DEVICES,
    COMMAND_GROUP_SECONDS,
    CONF_COMMAND_SPACING_MINUTES,
    CONF_HOLIDAY_DAYS,
    CONF_POLL_INTERVAL,
    CONF_REFRESH_TOKEN,
    CONFIRM_POLL_DELAY,
    DEFAULT_COMMAND_SPACING_MINUTES,
    DEFAULT_HOLIDAY_DAYS,
    DEFAULT_POLL_INTERVAL,
    DOMAIN,
    MAX_BACKOFF_INTERVAL,
    MAX_COMMAND_SPACING_MINUTES,
    MAX_HOLIDAY_DAYS,
    MIN_COMMAND_SPACING_MINUTES,
    MIN_HOLIDAY_DAYS,
    MIN_POLL_INTERVAL,
    MIN_QUOTA_PAUSE,
    QUOTA_BACKOFF_INTERVAL,
    QUOTA_PROBE_INTERVAL,
    QUOTA_RESUME_MARGIN,
    REQUEST_LOG_SAVE_DELAY,
    SCHEDULE_PARTIAL_RECHECK_DELAY,
    SCHEDULE_REFRESH_INTERVAL,
    SCHEDULE_RETRY_INTERVAL,
)
from .commands import DeferredCommand
from .quota import LEVEL_HARD, LEVEL_OK, QuotaThresholds, command_refusal, thresholds_from_options
from .schedule import (
    Plan,
    SchedulePlanError,
    ScheduleRequest,
    ScheduleState,
    apply_requests,
    limits_from_status,
    parse_plan,
    retry_delay,
    time_prg_for,
    validate_payload,
)

_LOGGER = logging.getLogger(__name__)
RATE_LIMIT_ISSUE = "rate_limited"
_RATE_LIMITED_WRITE = (
    "Thermowatt is rate limiting this account; the schedule can't be changed "
    "until a status poll succeeds again. Try later or use the app."
)
QUOTA_ISSUE = "quota"
COMMAND_DROPPED_ISSUE = "command_dropped"
COMMAND_DROPPED_MAYBE_CHANGED_ISSUE = "command_dropped_maybe_changed"


def _frost_refusal(plan) -> str:
    return f"The plan holds frost hours below {plan.floor} °C; change it in the Thermowatt app first"
STORAGE_VERSION = 1
# Besides the request log the store keeps, per heater serial, when the last
# switching event started and the last weekly plan written but not yet seen back.
STORE_EVENTS = "command_events"
STORE_PLANS = "written_plans"
PLATFORMS = [Platform.WATER_HEATER, Platform.SENSOR, Platform.BINARY_SENSOR]


@callback
def async_save_tokens(hass: HomeAssistant, entry: ConfigEntry, client: ThermowattClient) -> None:
    """Persist the client's current tokens in the entry if they changed."""
    access, refresh = client.tokens
    if not access or not refresh:
        return
    if (entry.data.get(CONF_ACCESS_TOKEN), entry.data.get(CONF_REFRESH_TOKEN)) == (access, refresh):
        return
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_ACCESS_TOKEN: access, CONF_REFRESH_TOKEN: refresh}
    )


# Entry data that changes without needing a reload: the session tokens
# (compared separately), the saved heater list and the legacy password.
_NO_RELOAD_KEYS = {CONF_ACCESS_TOKEN, CONF_REFRESH_TOKEN, CONF_DEVICES, CONF_PASSWORD}


def entry_snapshot(entry: ConfigEntry) -> tuple[dict, dict]:
    return dict(entry.options), {k: v for k, v in entry.data.items() if k not in _NO_RELOAD_KEYS}


def stored_tokens(entry: ConfigEntry) -> tuple[str | None, str | None]:
    return entry.data.get(CONF_ACCESS_TOKEN), entry.data.get(CONF_REFRESH_TOKEN)


def request_log_store(hass: HomeAssistant, entry: ConfigEntry) -> Store:
    """Where this entry's 24 h request log is kept between restarts."""
    return Store(hass, STORAGE_VERSION, f"{DOMAIN}.requests_{entry.entry_id}")


async def async_restore_request_log(store: Store, client: ThermowattClient) -> dict | None:
    """Load the saved request log into the client, before it sends anything.

    A store that can't be read must not stop the integration from starting:
    it then starts with an empty log (and counts from now). Returns what was
    saved (for the coordinator's own part of it), or None.
    """
    try:
        saved = await store.async_load()
        client.load_log(saved)
    except Exception:  # noqa: BLE001 - any storage or data fault
        _LOGGER.warning(
            "Could not restore the saved Thermowatt request log; counting from now on",
            exc_info=True,
        )
        return None
    return saved if isinstance(saved, dict) else None


def _holiday_days(options) -> int:
    """The saved length of a holiday set from the mode picker, kept inside its limits."""
    try:
        days = int(options.get(CONF_HOLIDAY_DAYS, DEFAULT_HOLIDAY_DAYS))
    except (TypeError, ValueError):
        return DEFAULT_HOLIDAY_DAYS
    return min(max(days, MIN_HOLIDAY_DAYS), MAX_HOLIDAY_DAYS)


def _same_value(left: object, right: object) -> bool:
    """The API sends numbers as strings ("55", "55.0"); compare as numbers when possible."""
    try:
        return float(left) == float(right)
    except (TypeError, ValueError):
        return str(left) == str(right)


@dataclass
class _PendingCommand:
    """A command the cloud accepted but the heater hasn't reported yet."""

    expected: dict[str, str]
    cancel_confirm: object = None  # unsubscribes the confirm timer
    confirming: bool = False  # True once the confirm poll is the next reading


class ThermowattCoordinator(DataUpdateCoordinator[dict[str, dict]]):
    """Polls /status for every device on the account, with backoff on errors."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        client: ThermowattClient,
        devices: list[dict],
        store: Store | None = None,
    ) -> None:
        configured = entry.options.get(CONF_POLL_INTERVAL, DEFAULT_POLL_INTERVAL)
        if configured < MIN_POLL_INTERVAL:
            _LOGGER.info(
                "Poll interval %s s is below the %s s minimum (Thermowatt asks for "
                "no more than one status read every 10 minutes); using %s s",
                configured, MIN_POLL_INTERVAL, MIN_POLL_INTERVAL,
            )
        self._base_interval = timedelta(seconds=max(configured, MIN_POLL_INTERVAL))
        super().__init__(
            hass, _LOGGER, config_entry=entry, name=DOMAIN, update_interval=self._base_interval
        )
        self.client: ThermowattClient = client
        # Refresh the token early enough that one poll lands before expiry.
        client.refresh_margin = self._base_interval.total_seconds() + 60
        self.devices = {d["seriale"]: d.get("nome", "Boiler") for d in devices if d.get("seriale")}
        # /user-info "type", e.g. "TMEC"; shown as the model ID on the device page.
        self.device_types = {d["seriale"]: d.get("type") for d in devices if d.get("seriale")}
        # What this setup was built from, so the update listener can tell a
        # real change (options, account, a new session from a flow: reload)
        # from this integration saving its own refreshed tokens (no reload).
        self.entry_snapshot = entry_snapshot(entry)
        self.persisted_tokens = stored_tokens(entry)
        # True from a rate-limit/quota rejection until the next good poll.
        # Commands are refused meanwhile, so they don't spend more quota.
        self.rate_limited = False
        # Heaters whose last /status said they are not connected to the cloud.
        self.offline: set[str] = set()
        self._pending: dict[str, _PendingCommand] = {}
        self._store = store
        self._quota_level_shown = LEVEL_OK
        # While polls are paused at the hard lock: when the next hourly probe is due.
        self._next_probe: float | None = None
        # Commands re-check the limit under this lock right before they send.
        self._command_lock = threading.Lock()
        # "Holiday" mode: how far ahead the mode picker sets it, and what today is
        # in Home Assistant's time zone (the client has no idea of either).
        client.holiday_days = _holiday_days(entry.options)
        client.today = lambda: dt_util.now().date()
        # Where the heater is on holiday until, as sent from here. The cloud
        # doesn't report it, so a holiday set in the app (or before a restart) is unknown.
        self.holiday_until: dict[str, datetime.date] = {}
        # The weekly plan of each heater, and the timer of its pending confirm read.
        self.schedules: dict[str, ScheduleState] = {serial: ScheduleState() for serial in self.devices}
        self._schedule_confirms: dict[str, object] = {}
        # One plan change or read at a time per heater: a change reads the plan,
        # edits it and writes it back, and two of them interleaving would drop one edit.
        self._schedule_locks: dict[str, asyncio.Lock] = {}
        self._schedule_timer: object = None  # the next automatic read
        # Set when shutdown starts: no timer may be set after that, or it outlives the entry.
        self._closing = False
        # Write commands per heater: when the open switching event started, and
        # the commands held back until the spacing ends (latest wins per kind).
        self._event_start: dict[str, float] = {}
        self._deferred: dict[str, dict[str, DeferredCommand]] = {}
        self._deferred_until: dict[str, float] = {}
        self._deferred_timers: dict[str, object] = {}
        # Heaters whose held batch is being sent right now: a command that comes
        # in meanwhile queues behind it (see _async_fire_deferred).
        self._firing: set[str] = set()
        # What the heater itself last showed for the values held commands changed,
        # so a held command that is dropped can put the display back.
        self._held_base: dict[str, dict[str, str | None]] = {}
        # When a poll may go out again after the cloud refused requests.
        self._cloud_next_poll: float | None = None
        # Save the request log (debounced) after every request, so a restart
        # doesn't forget what was already spent today.
        client.on_request = self._request_logged

    @property
    def base_interval(self) -> timedelta:
        """The configured poll interval, without any backoff."""
        return self._base_interval

    def normal_interval(self) -> timedelta:
        """The interval between polls when nothing is wrong: the configured one.

        There is no faster polling of any kind: Thermowatt asks for no more
        than one status read every 10 minutes.
        """
        return self._base_interval

    @property
    def _issue_id(self) -> str:
        return f"{RATE_LIMIT_ISSUE}_{self.config_entry.entry_id}"

    @callback
    def _async_rate_limit_issue(self, err: ThermowattRateLimitError | None) -> None:
        """Show a Repairs notice while rate limited; remove it when polling recovers."""
        if err is None:
            ir.async_delete_issue(self.hass, DOMAIN, self._issue_id)
            return
        minutes = round((self.update_interval or self._base_interval).total_seconds() / 60)
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            self._issue_id,
            is_fixable=False,
            is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=RATE_LIMIT_ISSUE,
            translation_placeholders={
                "retry": "hourly" if err.daily else f"in about {minutes} minutes",
                "interval": str(int(self._base_interval.total_seconds())),
            },
        )

    @callback
    def async_clear_issue(self) -> None:
        ir.async_delete_issue(self.hass, DOMAIN, self._issue_id)
        ir.async_delete_issue(self.hass, DOMAIN, self._quota_issue_id)
        ir.async_delete_issue(self.hass, DOMAIN, self._dropped_issue_id)
        self._quota_level_shown = LEVEL_OK

    # ------------------------------------------------------------------ request log

    def _request_logged(self) -> None:
        """Called from a worker thread after each request: schedule a save."""
        self.hass.loop.call_soon_threadsafe(self._async_schedule_save)

    @callback
    def _async_schedule_save(self) -> None:
        if self._store is not None:
            self._store.async_delay_save(self.export_state, REQUEST_LOG_SAVE_DELAY)

    async def async_shutdown(self) -> None:
        """Stop timers and write the request log out before unloading."""
        self._closing = True
        for pending in self._pending.values():
            if callable(pending.cancel_confirm):
                pending.cancel_confirm()
        self._pending.clear()
        for cancel in self._schedule_confirms.values():
            if callable(cancel):
                cancel()
        self._schedule_confirms.clear()
        if callable(self._schedule_timer):
            self._schedule_timer()
        self._schedule_timer = None
        # Held commands are dropped, not sent: a restart loses them.
        for cancel in self._deferred_timers.values():
            if callable(cancel):
                cancel()
        self._deferred_timers.clear()
        held, self._deferred = self._deferred, {}
        self._deferred_until.clear()
        for serial, batch in held.items():
            self._async_drop_held(serial, list(batch.items()), "Home Assistant reloaded or stopped the integration", notify=False)
        await super().async_shutdown()
        if self._store is not None:
            await self._store.async_save(self.export_state())

    # ------------------------------------------------------------------ stored state

    def export_state(self) -> dict:
        """The request log plus the command spacing and unconfirmed plans, as plain JSON data."""
        data = self.client.export_log()
        data[STORE_EVENTS] = dict(self._event_start)
        data[STORE_PLANS] = {
            serial: state.written.payload() for serial, state in self.schedules.items() if state.written is not None
        }
        return data

    def restore_state(self, saved: dict | None, now: float | None = None) -> None:
        """Take the command spacing and the unconfirmed plans back from the store. Damaged data is ignored."""
        if not isinstance(saved, dict):
            return
        now = time.time() if now is None else now
        events = saved.get(STORE_EVENTS)
        for serial, start in (events.items() if isinstance(events, dict) else ()):
            if serial not in self.devices or isinstance(start, bool) or not isinstance(start, (int, float)):
                continue
            if not math.isfinite(start):
                continue
            start = min(float(start), now)  # a clock that ran backwards
            if now - start < self.command_spacing:
                self._event_start[serial] = start
        plans = saved.get(STORE_PLANS)
        for serial, payload in (plans.items() if isinstance(plans, dict) else ()):
            if serial not in self.schedules:
                continue
            try:
                validate_payload(payload)
                self.schedules[serial].written = parse_plan(payload)
            except SchedulePlanError:
                continue

    # ------------------------------------------------------------------ command spacing

    @property
    def command_spacing(self) -> float:
        """Seconds between two switching events of one heater, from the options (10 to 60 minutes)."""
        try:
            minutes = int(self.config_entry.options.get(CONF_COMMAND_SPACING_MINUTES, DEFAULT_COMMAND_SPACING_MINUTES))
        except (TypeError, ValueError):
            minutes = DEFAULT_COMMAND_SPACING_MINUTES
        return float(min(max(minutes, MIN_COMMAND_SPACING_MINUTES), MAX_COMMAND_SPACING_MINUTES) * 60)

    def command_slot(self, serial: str, now: float | None = None) -> float | None:
        """None if a write command for this heater may go out now, else the epoch time it may.

        It may if no event is open, if it is within COMMAND_GROUP_SECONDS of the
        open event's start (the same event), or once the spacing has passed.
        While commands are already held, a new one joins them.
        """
        now = time.time() if now is None else now
        start = self._event_start.get(serial)
        if start is None:
            return None
        allowed = start + self.command_spacing
        if serial in self._firing:
            return now  # a held batch is going out: queue behind it, in request order
        if serial in self._deferred:
            return max(allowed, now)
        elapsed = now - start
        if elapsed < COMMAND_GROUP_SECONDS or elapsed >= self.command_spacing:
            return None
        return allowed

    def claim_event(self, serial: str, now: float | None = None) -> float | None:
        """Open a switching event if none is open (call right before sending); returns what to hand to release_event."""
        now = time.time() if now is None else now
        previous = self._event_start.get(serial)
        if previous is None or now - previous >= self.command_spacing:
            self._event_start[serial] = now
            self._async_schedule_save()
        return previous

    def release_event(self, serial: str, previous: float | None) -> None:
        """Nothing was sent after all: put the event start back as it was."""
        if previous is None:
            self._event_start.pop(serial, None)
        else:
            self._event_start[serial] = previous
        self._async_schedule_save()

    def schedule_held(self, serial: str) -> bool:
        """True while a set_schedule call waits for the end of the command spacing."""
        return "schedule" in self._deferred.get(serial, {})

    def deferred_state(self, serial: str) -> tuple[list[str], float | None]:
        """The kinds of command held for this heater and when they will go out."""
        return list(self._deferred.get(serial, {})), self._deferred_until.get(serial)

    @callback
    def async_defer_command(self, serial: str, kind: str, command: DeferredCommand, until: float) -> None:
        """Hold a write command until `until`; a later one of the same kind replaces it.

        Call this before the held values are shown: what the heater shows now is
        remembered, so a dropped command can put it back.
        """
        reading = (self.data or {}).get(serial) or {}
        if serial not in self._deferred and serial not in self._firing:
            self._held_base[serial] = {}  # nothing held, nothing in flight: start from what is shown now
        base = self._held_base.setdefault(serial, {})
        for key in command.changes:
            base.setdefault(key, reading.get(key))
        batch = self._deferred.setdefault(serial, {})
        batch.pop(kind, None)
        batch[kind] = command
        self._deferred_until[serial] = until
        # While this heater's batch is going out, the queue is sent right after it.
        if serial not in self._deferred_timers and serial not in self._firing:
            timer = self._call_later(max(until - time.time(), 0), functools.partial(self._async_fire_deferred, serial))
            if timer is not None:
                self._deferred_timers[serial] = timer
        self.async_update_listeners()

    @callback
    def async_defer_schedule(self, serial: str, request: ScheduleRequest, until: float) -> None:
        """Hold a set_schedule call until `until`, merged with the ones already held.

        The calls are kept in order and applied to the plan read at send time,
        so a later call wins on the weekdays it gives and the others stay. What
        can be refused now is refused now: the rate limit, the quota guard and,
        against the plan last read, everything the plan itself would refuse.
        """
        if self.rate_limited:
            raise HomeAssistantError(_RATE_LIMITED_WRITE)
        held = self._deferred.get(serial, {}).get("schedule")
        requests = (held.schedule if held is not None and held.schedule else ()) + (request,)
        needed = 3 if any(r.tcomfort is not None for r in requests) else 2
        if (refusal := self.command_refusal("schedule") or self._schedule_room_refusal(needed)) is not None:
            raise HomeAssistantError(refusal)
        state = self.schedules[serial]
        if (plan := state.plan) is not None:
            read = f" (checked against the plan read at {self._local_clock(state.read_at)})" if state.read_at else ""
            if plan.has_frost_hours:
                raise ServiceValidationError(f"{_frost_refusal(plan)}{read}")
            low, high = limits_from_status((self.data or {}).get(serial))
            try:
                apply_requests(plan, requests, low, high)
            except SchedulePlanError as err:
                raise ServiceValidationError(f"{err}{read}") from err
        self.async_defer_command(
            serial, "schedule", DeferredCommand("schedule", None, (), {}, schedule=requests), until
        )

    async def _async_send_held_schedule(self, serial: str, requests: tuple[ScheduleRequest, ...]) -> bool:
        """Write the merged plan change of the held set_schedule calls; True if a plan went out."""
        low, high = limits_from_status((self.data or {}).get(serial))
        hold = [r.tcomfort for r in requests if r.tcomfort is not None]
        has_days = any(r.days for r in requests)
        return await self.async_write_plan(
            serial,
            lambda plan: apply_requests(plan, requests, low, high),
            tcomfort=hold[-1] if hold else None,
            time_prg=None if has_days else "0",
            deferred=True,
        )

    async def _async_fire_deferred(self, serial: str, _now: object = None) -> None:
        """The spacing has ended: send what was held as one new event.

        Commands that arrive while it is being sent are queued and go out right
        after it, in the same event and in the order they were requested, so
        the last request of the user is the last one the heater sees.
        """
        self._deferred_timers.pop(serial, None)
        until = self._deferred_until.get(serial)
        if self._closing or not self._deferred.get(serial):
            return
        if until is not None and time.time() < until - 1:
            # The wall clock stepped back after the timer was set: not yet.
            timer = self._call_later(until - time.time(), functools.partial(self._async_fire_deferred, serial))
            if timer is not None:
                self._deferred_timers[serial] = timer
            return
        previous = self._event_start.get(serial)
        self._event_start[serial] = time.time()
        self._firing.add(serial)
        went_out = unclear = False
        try:
            while not self._closing and (batch := self._deferred.pop(serial, None)):
                self._deferred_until.pop(serial, None)
                batch_out, batch_unclear = await self._async_send_batch(serial, batch)
                went_out, unclear = went_out or batch_out, unclear or batch_unclear
        finally:
            self._firing.discard(serial)
        if serial not in self._deferred:
            self._held_base.pop(serial, None)  # nothing held any more: the next hold starts fresh
        if went_out or unclear:
            # An unclear failure may still have switched the heater: the event stays open.
            self._async_schedule_save()
        else:
            self.release_event(serial, previous)
        self.async_update_listeners()

    async def _async_send_batch(self, serial: str, batch: dict[str, DeferredCommand]) -> tuple[bool, bool]:
        """Send one held batch: (a command went out, a failure left it unclear whether one did).

        What did not go out is dropped and shown as dropped, except after an unload: then it is dropped silently.
        """
        sent: list[DeferredCommand] = []
        dropped: list[tuple[str, DeferredCommand]] = []
        reason = ""
        unclear = False
        maybe_changed = False  # something of a dropped command may have reached the heater
        for kind, held in batch.items():
            if self._closing:
                dropped.append((kind, held))
                reason = reason or "Home Assistant reloaded or stopped the integration"
                continue
            if self.rate_limited:
                dropped.append((kind, held))
                reason = reason or "the cloud is rate limiting this account"
                continue
            if held.schedule is not None:
                try:
                    if await self._async_send_held_schedule(serial, held.schedule):
                        sent.append(held)
                except Exception as err:  # noqa: BLE001 - a held plan change that fails is dropped and shown, never swallowed
                    dropped.append((kind, held))
                    reason = str(err) if isinstance(err, HomeAssistantError) else f"it failed ({err!r})"
                    # The heater may have switched even though the plan was not completed.
                    plan_open = bool(getattr(err, "event_open", False))
                    unclear = unclear or plan_open
                    maybe_changed = maybe_changed or plan_open
                continue
            try:
                refusal = await self.hass.async_add_executor_job(self.send_command, held.command, held.func, *held.args)
            except ThermowattRateLimitError as err:
                if not self.rate_limited:
                    self.async_cloud_refused(err)
                dropped.append((kind, held))
                reason = f"the cloud refused it ({err})"
                continue
            except ThermowattApiError as err:
                dropped.append((kind, held))
                reason = f"it failed ({err})"
                unclear = unclear or isinstance(err, ThermowattUncertainError)
                maybe_changed = maybe_changed or isinstance(err, ThermowattUncertainError)
                continue
            finally:
                self.async_update_quota_state()
            if refusal is not None:
                dropped.append((kind, held))
                reason = refusal
                continue
            sent.append(held)
        if sent:
            changes: dict[str, str] = {}
            for held in sent:
                if held.after_send is not None:
                    held.after_send()
                changes.update(held.changes)
            if any(held.schedule is None for held in sent):
                self.async_expect_command(serial, changes)  # a plan write has its own confirm read
        self._async_drop_held(
            serial, dropped, reason, sent=sent, notify=not self._closing, maybe_changed=maybe_changed
        )
        if sent:
            # What went out is what the heater has now: the base for what is held next.
            base = self._held_base.get(serial)
            if base is not None:
                for held in sent:
                    for key, value in held.changes.items():
                        if key in base:
                            base[key] = value
            if not dropped:
                self.async_dropped_notice_clear()
        return bool(sent), unclear

    @callback
    def async_dropped_notice_clear(self) -> None:
        """A command went out or a poll succeeded: the notice about a dropped held command is done."""
        ir.async_delete_issue(self.hass, DOMAIN, self._dropped_issue_id)

    @property
    def _dropped_issue_id(self) -> str:
        return f"{COMMAND_DROPPED_ISSUE}_{self.config_entry.entry_id}"

    @callback
    def _async_drop_held(
        self,
        serial: str,
        dropped: list[tuple[str, DeferredCommand]],
        reason: str,
        *,
        sent: list[DeferredCommand] | None = None,
        notify: bool = True,
        maybe_changed: bool = False,
    ) -> None:
        """Held commands that will never go out: put the display back to what the heater showed, and say so.

        Without this the heater would keep showing the dropped values until the
        next poll. A command of the same batch that did go out keeps its values.
        `maybe_changed`: part of a dropped command may have reached the heater
        (a hold temperature went out, or the cloud did not answer clearly), so
        the notice must not say that the heater was not changed.
        """
        if not dropped:
            return
        kinds = ", ".join(kind for kind, _ in dropped)
        _LOGGER.warning("Held Thermowatt command(s) dropped and not sent (%s): %s", kinds, reason)
        base = self._held_base.get(serial, {})
        restore: dict[str, str | None] = {}
        for _, held in dropped:
            for key in held.changes:
                restore[key] = base.get(key)
        for held in sent or ():
            for key, value in held.changes.items():
                if key in restore:
                    restore[key] = value
        # Values a later held command still wants keep that command's value.
        for held in (self._deferred.get(serial) or {}).values():
            for key, value in held.changes.items():
                if key in restore:
                    restore[key] = value
        reading = (self.data or {}).get(serial)
        if reading is not None:
            for key, value in restore.items():
                if value is None:
                    reading.pop(key, None)
                else:
                    reading[key] = value
        if serial not in self._deferred:
            self._held_base.pop(serial, None)
        if notify:
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                self._dropped_issue_id,
                is_fixable=False,
                is_persistent=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=COMMAND_DROPPED_MAYBE_CHANGED_ISSUE if maybe_changed else COMMAND_DROPPED_ISSUE,
                translation_placeholders={"kinds": kinds, "reason": reason},
            )
        self.async_update_listeners()

    # ------------------------------------------------------------------ request quota

    @property
    def _quota_issue_id(self) -> str:
        return f"{QUOTA_ISSUE}_{self.config_entry.entry_id}"

    @property
    def quota_limits(self) -> QuotaThresholds:
        """Warn, soft and hard limit, as configured. Not scaled by the heater count:
        the cloud's quota may be per account or per device, and that is not known."""
        return thresholds_from_options(self.config_entry.options)

    def quota_sent(self) -> int:
        """Requests attempted in the last 24 h."""
        return self.client.request_counts()["total"]

    def quota_level(self) -> str:
        return self.quota_limits.level(self.quota_sent())

    def command_refusal(self, command: str) -> str | None:
        """Why this command can't be sent at the current quota level, or None."""
        sent, limits = self.quota_sent(), self.quota_limits
        return command_refusal(limits.level(sent), command, sent, limits)

    @callback
    def async_update_quota_state(self) -> None:
        """Raise, change or clear the Repairs notice when the quota level changes."""
        sent, limits = self.quota_sent(), self.quota_limits
        level = limits.level(sent)
        if level == self._quota_level_shown:
            return
        self._quota_level_shown = level
        if level == LEVEL_OK:
            ir.async_delete_issue(self.hass, DOMAIN, self._quota_issue_id)
            return
        _LOGGER.warning(
            "Thermowatt request quota: %s requests in the last 24 h (warn %s, soft lock %s, hard lock %s)",
            sent, limits.warn, limits.soft, limits.hard,
        )
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            self._quota_issue_id,
            is_fixable=False,
            is_persistent=False,
            severity=ir.IssueSeverity.ERROR if level == LEVEL_HARD else ir.IssueSeverity.WARNING,
            translation_key=f"{QUOTA_ISSUE}_{level}",
            translation_placeholders={
                "count": str(sent),
                "warn": str(limits.warn),
                "soft": str(limits.soft),
                "hard": str(limits.hard),
            },
        )

    def send_command(self, command: str, func, *args) -> str | None:
        """Send one command from a worker thread; the refusal text if the quota forbids it.

        The limit is read again here, under a lock, right before sending: two
        commands that both passed the first check can't both go out at the
        last free request.
        """
        with self._command_lock:
            if (refusal := self.command_refusal(command)) is not None:
                return refusal
            try:
                func(*args)
            except ThermowattRateLimitError as err:
                self._cloud_refused_from_thread(err)
                raise
        return None

    def _cloud_refused_from_thread(self, err: ThermowattRateLimitError) -> None:
        """A request of a worker thread was refused by the cloud: lock like a poll does, on the event loop."""
        self.hass.loop.call_soon_threadsafe(self.async_cloud_refused, err)

    def _planned_requests(self) -> int:
        """What one poll may spend: a status per heater, plus one token renewal."""
        return len(self.devices) + 1

    def _hard_lock_pause(self) -> float | None:
        """Seconds to pause polling at the hard lock, or None if polling may go on.

        A poll goes ahead only if everything it may spend still fits under the
        hard limit, so it can't overshoot it by a heater's worth of requests.
        """
        # Polling needs fewer than this many entries in the 24 h window.
        room = max(1, self.quota_limits.hard - self._planned_requests() + 1)
        if self.quota_sent() < room:
            return None
        wait = self.client.seconds_until_below(room) + QUOTA_RESUME_MARGIN
        return min(max(wait, MIN_QUOTA_PAUSE), QUOTA_BACKOFF_INTERVAL)

    def _probe_wanted(self) -> bool:
        """True where an hourly probe makes sense: at the hard limit itself, or once
        the cloud has refused requests. In the reserve band below the hard limit
        nothing is probed, so the last requests stay free for `off` and `auto`."""
        return self.rate_limited or self.quota_sent() >= self.quota_limits.hard

    def _probe_due(self, now: float) -> bool:
        """While locked: True once an hour, to read one heater and see if the cloud still refuses.

        The window is rolling and conservative; the cloud may reset its own
        count at a fixed time instead. A probe is a status read of one heater,
        never a command, and costs about 2 requests: the access token has
        expired during the hour of pause, so it is renewed first (the 401 path
        would make it 3). That is up to about 48 requests a day while locked,
        and they count towards the limit like any other.
        """
        if self._next_probe is None:
            self._next_probe = now + QUOTA_PROBE_INTERVAL
        # A poll that fires a few seconds early must not postpone the probe by a whole interval.
        if now + 5 < self._next_probe:
            return False
        self._next_probe = now + QUOTA_PROBE_INTERVAL
        return True

    # ------------------------------------------------------------------ holiday

    def default_holiday_end(self) -> datetime.date:
        """The end date the "holiday" operation mode sends: today plus the configured days."""
        return self.client.today() + timedelta(days=self.client.holiday_days)

    def holiday_end_for(self, serial: str) -> datetime.date | None:
        """Where this heater's holiday ends, if it was set from here and has not ended yet."""
        end = self.holiday_until.get(serial)
        return end if end is not None and end >= self.client.today() else None

    # ------------------------------------------------------------------ weekly schedule

    def _call_later(self, delay: float, action):
        """`async_call_later`, except that nothing is scheduled once shutdown has started."""
        if self._closing:
            return None
        return async_call_later(self.hass, delay, action)

    def _guarded(self, command: str, func, *args):
        """From a worker thread: (refusal, None) if the quota forbids `command`, else (None, func(*args)).

        The limit is read again under the lock, right before the request, as
        in `send_command`. Reads of the plan are commands for this purpose:
        both are refused at the soft and the hard lock.
        """
        with self._command_lock:
            if (refusal := self.command_refusal(command)) is not None:
                return refusal, None
            try:
                return None, func(*args)
            except ThermowattRateLimitError as err:
                self._cloud_refused_from_thread(err)
                raise

    def _schedule_room_refusal(self, needed: int) -> str | None:
        """Why a change that takes `needed` requests may not start now, or None.

        It must finish below the soft lock, or its last step would be refused
        after the first ones went out (a changed Tcomfort and an unchanged plan).
        """
        sent, limits = self.quota_sent(), self.quota_limits
        if sent + needed <= limits.soft:
            return None
        return (
            f"{sent} requests went to Thermowatt in the last 24 hours. Changing the schedule "
            f"takes up to {needed} and has to finish below the soft limit of {limits.soft}. "
            "Try later or use the app."
        )

    def _schedule_lock(self, serial: str) -> asyncio.Lock:
        return self._schedule_locks.setdefault(serial, asyncio.Lock())

    def _schedule_failed(
        self, state: ScheduleState, message: str, now: float, *, invalid: bool = False
    ) -> ScheduleState:
        """Keep the old plan, flag it stale. `invalid`: the heater answered with a plan we refuse."""
        if not state.stale:
            _LOGGER.warning("Could not read the Thermowatt schedule: %s", message)
        state.stale = True
        state.error = message
        if invalid:
            state.parse_failures += 1
        state.next_try = now + retry_delay(state.parse_failures, SCHEDULE_RETRY_INTERVAL, SCHEDULE_REFRESH_INTERVAL)
        self.async_update_listeners()
        return state

    async def async_read_schedule(self, serial: str, *, expected: Plan | None = None) -> ScheduleState:
        async with self._schedule_lock(serial):
            return await self._read_schedule_locked(serial, expected)

    async def _read_schedule_locked(self, serial: str, expected: Plan | None) -> ScheduleState:
        """Read one heater's plan (one request) and remember it if it is valid.

        An empty or invalid reply never replaces the remembered plan: it is
        kept and flagged stale. With `expected`, the read after a write also
        says whether the heater shows what was written (`mismatch`).
        """
        state = self.schedules[serial]
        if self.rate_limited:
            return state
        now = time.time()
        try:
            refusal, raw = await self.hass.async_add_executor_job(
                self._guarded, "schedule_read", self.client.get_schedule, serial
            )
        except ThermowattApiError as err:
            return self._schedule_failed(state, str(err), now)
        finally:
            self.async_update_quota_state()
        if refusal is not None:
            state.next_try = now + SCHEDULE_RETRY_INTERVAL
            return state
        low, high = limits_from_status((self.data or {}).get(serial))
        try:
            plan = parse_plan(raw, low, high)
        except SchedulePlanError as err:
            return self._schedule_failed(state, str(err), now, invalid=True)
        state.plan, state.read_at, state.stale, state.error = plan, now, False, None
        state.parse_failures = 0
        state.next_try = now + SCHEDULE_REFRESH_INTERVAL
        self._check_pending_hold(state, plan, now)
        # The plan written last is compared on every read until one shows it:
        # the confirm read, or after a restart the first read of all.
        target = expected if expected is not None else state.written
        if target is not None:
            was_mismatch = state.mismatch
            state.mismatch = plan.days != target.days
            if not state.mismatch and state.written is not None:
                state.written = None
                self._async_schedule_save()
            elif state.mismatch and not was_mismatch:
                _LOGGER.warning(
                    "The Thermowatt heater %s does not show the schedule that was written; "
                    "the cloud may be slow or the app may have changed it at the same time", serial,
                )
        self.async_update_listeners()
        return state

    @staticmethod
    def _check_pending_hold(state: ScheduleState, plan: Plan, now: float) -> None:
        """After a half write the flag is only cleared by a plan that shows the hold that went out.

        A re-read that returns the old plan (the cloud did not apply the hold,
        or the app changed it back) keeps the plan flagged, with a hint.
        """
        if state.pending_hold is None:
            return
        if plan.base_temperature == state.pending_hold:
            state.pending_hold = None
            return
        state.stale = True
        state.error = (
            f"Hold temperature set to {state.pending_hold} °C, plan still at "
            f"{plan.base_temperature} °C, run the change again"
        )
        state.next_try = now + SCHEDULE_RETRY_INTERVAL

    def _local_now(self):
        """Now in Home Assistant's time zone (overridden in tests)."""
        return dt_util.now()

    @staticmethod
    def _local_clock(epoch: float) -> str:
        return dt_util.as_local(dt_util.utc_from_timestamp(epoch)).strftime("%H:%M")

    async def async_write_plan(
        self,
        serial: str,
        change: Callable[[Plan], Plan],
        *,
        tcomfort: int | None = None,
        time_prg: str | None = None,
        deferred: bool = False,
    ) -> bool:
        """Write a changed weekly plan; False if nothing needed to change.

        The change is built on a plan read right before (so another day the
        app just edited is kept), checked, and only then sent. A plan that
        reads back empty or invalid is never written over. Every request goes
        through the quota guard and nothing starts that could not finish below
        the soft lock. `tcomfort` is the app's way of changing the hold
        temperature: POST /tcomfort first, and `change` then moves the hours
        that held the old value. `time_prg` defaults to the local minute of
        the week, like the app. `deferred`: the caller is the held batch of a
        command spacing that has just ended, so the spacing is not checked.
        A failure carries `event_open`: whether the heater may have switched.
        """
        state = self.schedules[serial]
        if self.rate_limited:
            raise HomeAssistantError(_RATE_LIMITED_WRITE)
        async with self._schedule_lock(serial):
            return await self._write_plan_locked(serial, change, tcomfort, time_prg, deferred)

    async def _write_plan_locked(
        self,
        serial: str,
        change: Callable[[Plan], Plan],
        tcomfort: int | None,
        time_prg: str | None,
        deferred: bool = False,
    ) -> bool:
        state = self.schedules[serial]
        if self.rate_limited:  # it may have started while this call waited for the lock
            raise HomeAssistantError(_RATE_LIMITED_WRITE)
        needed = 3 if tcomfort is not None else 2
        if (refusal := self.command_refusal("schedule") or self._schedule_room_refusal(needed)) is not None:
            raise HomeAssistantError(refusal)
        if not deferred and (until := self.command_slot(serial)) is not None:
            # Only reached when a command opened an event while this call waited
            # for the lock: the service holds a call that comes inside the spacing.
            allowed = dt_util.as_local(dt_util.utc_from_timestamp(until)).strftime("%H:%M")
            raise HomeAssistantError(
                f"Thermowatt asks for no more than one switching event every "
                f"{round(self.command_spacing / 60)} minutes per heater; the schedule can be "
                f"changed again from {allowed}. Nothing was written."
            )
        event_before: float | None = None
        claimed = wrote = unclear = False
        try:
            refusal, raw = await self.hass.async_add_executor_job(
                self._guarded, "schedule", self.client.get_schedule, serial
            )
            if refusal is not None:
                raise HomeAssistantError(refusal)
            low, high = limits_from_status((self.data or {}).get(serial))
            try:
                fresh = parse_plan(raw, low, high)
            except SchedulePlanError as err:
                self._schedule_failed(state, str(err), time.time(), invalid=True)
                raise HomeAssistantError(f"{err}. Nothing was written.") from err
            state.plan, state.read_at, state.stale, state.error = fresh, time.time(), False, None
            state.parse_failures = 0
            self._check_pending_hold(state, fresh, time.time())
            if fresh.has_frost_hours:
                # Its base temperature would be read off the wrong hours and written back.
                raise ServiceValidationError(_frost_refusal(fresh))
            try:
                new_plan = change(fresh)
            except SchedulePlanError as err:
                raise ServiceValidationError(str(err)) from err
            # After a half write the heater holds pending_hold, not the plan's base:
            # setting the base again must still send the hold.
            hold_changes = tcomfort is not None and (
                tcomfort != fresh.base_temperature
                or state.pending_hold not in (None, tcomfort)
            )
            if new_plan.days == fresh.days and not hold_changes:
                return False
            if time_prg is None:
                time_prg = time_prg_for(self._local_now())
            # The plan is built and checked before anything is sent: an invalid
            # plan must not leave a changed Tcomfort behind.
            payload = new_plan.payload(time_prg)
            try:
                validate_payload(payload)
            except SchedulePlanError as err:
                raise HomeAssistantError(f"{err}. Nothing was written.") from err
            event_before, claimed = self.claim_event(serial), True
            if hold_changes:
                refusal, _ = await self.hass.async_add_executor_job(
                    self._guarded, "tcomfort", self.client.set_tcomfort, serial, tcomfort
                )
                if refusal is not None:
                    raise HomeAssistantError(refusal)
                wrote = True
            try:
                refusal, _ = await self.hass.async_add_executor_job(
                    self._guarded, "schedule", self.client.set_schedule, serial, payload
                )
                if refusal is not None:
                    raise HomeAssistantError(refusal)
                wrote = True
            except (SchedulePlanError, ThermowattApiError, HomeAssistantError) as err:
                if hold_changes:
                    message = (
                        f"The hold temperature was changed to {tcomfort} °C but writing the plan "
                        f"failed ({err}). Run the change again."
                    )
                    self._schedule_half_written(serial, state, message, tcomfort)
                    raise HomeAssistantError(message) from err
                if isinstance(err, SchedulePlanError):
                    raise HomeAssistantError(f"{err}. Nothing was written.") from err
                raise
        except ThermowattApiError as err:
            unclear = isinstance(err, ThermowattUncertainError)
            failure = HomeAssistantError(f"Thermowatt schedule request failed: {err}")
            failure.event_open = claimed and (wrote or unclear)
            raise failure from err
        except HomeAssistantError as err:
            err.event_open = claimed and (wrote or unclear)
            raise
        except Exception as err:
            # A bug: once the event is claimed a request may already have gone out, so keep it open.
            if claimed:
                unclear = True
            try:
                err.event_open = claimed
            except AttributeError:
                pass
            raise
        finally:
            if claimed and not wrote and not unclear:
                self.release_event(serial, event_before)
            self.async_update_quota_state()
        written = Plan(new_plan.days, payload["Time_prg"], new_plan.floor)
        # Shown as written; the confirm read some seconds later is the truth.
        state.plan, state.read_at, state.stale, state.error, state.mismatch = written, time.time(), False, None, False
        # Not confirmed until a read returns it; kept in the store across a restart.
        state.written = written
        self._async_schedule_save()
        if hold_changes:
            state.pending_hold = None
        # A plan-only write leaves a half written hold in place: keep the hint.
        self._check_pending_hold(state, written, time.time())
        self.async_update_listeners()
        previous = self._schedule_confirms.pop(serial, None)
        if callable(previous):
            previous()
        self._schedule_confirms[serial] = self._call_later(
            CONFIRM_POLL_DELAY, functools.partial(self._async_confirm_schedule, serial, written)
        )
        return True

    def _schedule_half_written(self, serial: str, state: ScheduleState, message: str, hold: int | None) -> None:
        """Tcomfort went out but the plan did not: the plan shown is no longer what the heater has.

        The old plan stays visible but flagged stale, and the plan is read again
        in a few minutes instead of at the next regular read.
        """
        state.stale, state.error, state.pending_hold = True, message, hold
        state.next_try = time.time() + SCHEDULE_PARTIAL_RECHECK_DELAY
        previous = self._schedule_confirms.pop(serial, None)
        if callable(previous):
            previous()
        self._schedule_confirms[serial] = self._call_later(
            SCHEDULE_PARTIAL_RECHECK_DELAY, functools.partial(self._async_confirm_schedule, serial, None)
        )
        self.async_update_listeners()

    async def async_start_schedule_reads(self) -> None:
        """Read every heater's plan now, then again every SCHEDULE_REFRESH_INTERVAL.

        One request per heater each time. A heater whose plan could not be read
        (failed, invalid, or refused by the quota guard) is tried again after
        SCHEDULE_RETRY_INTERVAL. The status polls are not involved: a plan that
        can't be read never makes a status poll fail.
        """
        await self._async_schedule_tick()

    async def _async_schedule_tick(self, _now: object = None) -> None:
        self._schedule_timer = None
        if self._closing:
            return
        for serial in self.devices:
            if serial not in self.offline:
                await self.async_read_schedule(serial)
        # Each heater that could not be read has its own delay: a plan returned
        # in an invalid form is asked for less and less often (30 min, 1 h, 2 h
        # ... up to the normal 6 h), a plain network error again after 30 min.
        # The shortest one decides when the next round starts.
        delays = [
            retry_delay(state.parse_failures, SCHEDULE_RETRY_INTERVAL, SCHEDULE_REFRESH_INTERVAL)
            for state in self.schedules.values()
            if state.plan is None or state.stale
        ]
        delay = min(delays) if delays else SCHEDULE_REFRESH_INTERVAL
        self._schedule_timer = self._call_later(delay, self._async_schedule_tick)

    async def _async_confirm_schedule(self, serial: str, expected: Plan | None, _now: object = None) -> None:
        self._schedule_confirms.pop(serial, None)
        if self._closing:
            return
        await self.async_read_schedule(serial, expected=expected)

    # ------------------------------------------------------------------ delayed confirmation

    @callback
    def async_expect_command(self, serial: str, changes: dict[str, str]) -> None:
        """A command was accepted and shown optimistically; confirm it later.

        The device reports commands with a delay, so a reading taken right
        after one can still show the old mode. Until one confirm poll
        CONFIRM_POLL_DELAY seconds from now, readings that disagree don't
        overwrite what was commanded; the confirm poll's reading is the truth.
        """
        previous = self._pending.pop(serial, None)
        if previous is not None and callable(previous.cancel_confirm):
            previous.cancel_confirm()
        pending = _PendingCommand(expected=dict(changes))
        pending.cancel_confirm = self._call_later(CONFIRM_POLL_DELAY, functools.partial(self._async_confirm, serial))
        self._pending[serial] = pending

    async def _async_confirm(self, serial: str, _now: object = None) -> None:
        pending = self._pending.get(serial)
        if pending is None:
            return
        pending.cancel_confirm = None
        if self.rate_limited or self._hard_lock_pause() is not None:
            # No request to spare; the next regular poll is the truth.
            self._pending.pop(serial, None)
            return
        pending.confirming = True
        try:
            await self.async_refresh()
        finally:
            self._pending.pop(serial, None)

    def _hold_commanded(self, readings: dict[str, dict], offline: set[str]) -> None:
        """Keep commanded values on readings that don't show them yet."""
        for serial, pending in list(self._pending.items()):
            reading = readings.get(serial)
            if reading is None or serial in offline:
                continue
            if pending.confirming:
                del self._pending[serial]  # this reading is the truth
                continue
            if all(_same_value(reading.get(key), value) for key, value in pending.expected.items()):
                if callable(pending.cancel_confirm):
                    pending.cancel_confirm()
                del self._pending[serial]  # the device caught up
                continue
            reading.update(pending.expected)
        for serial, batch in self._deferred.items():
            reading = readings.get(serial)
            if reading is None or serial in offline:
                continue
            base = self._held_base.setdefault(serial, {})
            for held in batch.values():
                for key in held.changes:
                    base[key] = reading.get(key)  # what the heater itself reports now
            for held in batch.values():
                reading.update(held.changes)

    @callback
    def async_start_rate_limited(self, err: ThermowattRateLimitError) -> None:
        """Start after a rate limit at setup: no data yet, first poll after the backoff."""
        self.rate_limited = True
        self._back_off(err.retry_after, quota=err.daily)
        self._cloud_next_poll = time.time() + self.update_interval.total_seconds()
        self._async_rate_limit_issue(err)
        self.async_set_update_error(UpdateFailed(f"{err}; first poll in {self.update_interval}"))

    def _read_every_heater(self, only: str | None = None) -> tuple[dict[str, dict], set[str]]:
        """One /status per heater: the only request a poll makes.

        The heater list itself (/user-info) is read once, at setup. A heater
        the cloud can't reach keeps its last reading and is reported offline.
        With `only` (the hourly probe), just that heater is read and the
        others keep what they showed.
        """
        previous = self.data or {}
        readings: dict[str, dict] = {} if only is None else dict(previous)
        offline: set[str] = set() if only is None else set(self.offline)
        for serial in self.devices if only is None else [only]:
            try:
                readings[serial] = self.client.get_status(serial)
                offline.discard(serial)
            except ThermowattDeviceOfflineError:
                readings[serial] = previous.get(serial, {})
                offline.add(serial)
        return readings, offline

    @callback
    def async_cloud_refused(self, err: ThermowattRateLimitError) -> None:
        """The cloud refused a request (any kind): nothing more goes out until the next scheduled poll.

        One place for every path, so a command, a plan request and a poll lock
        the account the same way.
        """
        if self._closing:
            return  # unloaded meanwhile: no lock, no notice
        if err.daily and not self.rate_limited:
            _LOGGER.warning(
                "Thermowatt daily request limit reached; checking hourly until it resets. "
                "If this repeats, raise the poll interval under Configure."
            )
        self.rate_limited = True
        self._back_off(err.retry_after, quota=err.daily)
        self._cloud_next_poll = time.time() + self.update_interval.total_seconds()
        self._async_rate_limit_issue(err)

    def _back_off(self, retry_after: float | None, quota: bool = False) -> None:
        if quota:
            # Daily quota exhausted: the reset time is unknown, so check hourly
            # rather than spending requests that will only be refused.
            self.update_interval = max(
                timedelta(seconds=QUOTA_BACKOFF_INTERVAL),
                timedelta(seconds=retry_after or 0),
                self._base_interval,
            )
            return
        # A lock pause can be shorter than the base interval; a retry never is.
        current = max(self.update_interval or self._base_interval, self._base_interval)
        wanted = max(current * 2, timedelta(seconds=retry_after or 0))
        ceiling = max(timedelta(seconds=MAX_BACKOFF_INTERVAL), self._base_interval)
        self.update_interval = min(wanted, ceiling)

    async def _async_update_data(self) -> dict[str, dict]:
        if self.rate_limited and self._cloud_next_poll is not None and time.time() + 5 < self._cloud_next_poll:
            # The cloud itself refused requests: whatever the local count says,
            # nothing goes out before the next scheduled poll (the probe).
            return self.data or {}
        pause = self._hard_lock_pause()
        probe = False
        if pause is None:
            self._next_probe = None
        else:
            probe_serial = next(iter(self.devices), None)
            if self._probe_wanted() and probe_serial is not None and self._probe_due(time.time()):
                probe = True
            else:
                if not self._probe_wanted():
                    self._next_probe = None  # the probe clock starts when the hard limit is reached
                # Locked: nothing more is sent. Wait until the oldest requests
                # have aged out of the 24 h window, keep what we know.
                self.update_interval = timedelta(seconds=pause)
                self.async_update_quota_state()
                return self.data or {}
        try:
            data, offline = await self.hass.async_add_executor_job(
                self._read_every_heater, probe_serial if probe else None
            )
        except ThermowattAuthError as err:
            # Stops polling and asks the user to re-authenticate. We never
            # retry a password login automatically.
            raise ConfigEntryAuthFailed(str(err)) from err
        except ThermowattRateLimitError as err:
            self.async_cloud_refused(err)
            raise UpdateFailed(f"{err}; backing off to {self.update_interval}") from err
        except ThermowattApiError as err:
            self._back_off(None)
            raise UpdateFailed(f"{err}; backing off to {self.update_interval}") from err
        finally:
            # A refresh may have rotated the tokens even if the poll failed.
            # Record them first: Home Assistant runs the update listener as
            # soon as the entry is saved, and it must see this as our save.
            if all(self.client.tokens):
                self.persisted_tokens = tuple(self.client.tokens)
            async_save_tokens(self.hass, self.config_entry, self.client)
            self.async_update_quota_state()

        self.offline = offline
        self._hold_commanded(data, offline)
        if self.rate_limited:
            self._async_rate_limit_issue(None)
        self.rate_limited = False
        self._cloud_next_poll = None
        self.async_dropped_notice_clear()
        if probe and (pause := self._hard_lock_pause()) is not None:
            _LOGGER.info(
                "Thermowatt answered a status probe while the local request count is at "
                "the hard limit (%s in 24 h); the cloud may have reset its own count. "
                "Polling stays paused until the local count drops.",
                self.quota_sent(),
            )
            # A real read just went out: the next full poll is no sooner than the base interval.
            self.update_interval = timedelta(seconds=max(pause, self._base_interval.total_seconds()))
            return data
        normal = self.normal_interval()
        if self.update_interval != normal:
            _LOGGER.info("Thermowatt poll recovered; back to %s interval", normal)
            self.update_interval = normal
        return data


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Start one account: reuse its session, read its heaters, start polling."""
    data = entry.data
    # A password is only stored by versions before 0.3.0; it is deleted
    # below as soon as there is a working session.
    client = ThermowattClient(
        data[CONF_EMAIL], data.get(CONF_PASSWORD), data[CONF_DEVICE_UUID], data[CONF_APP_VERSION],
        access_token=data.get(CONF_ACCESS_TOKEN), refresh_token=data.get(CONF_REFRESH_TOKEN),
    )
    # What was already sent today counts from the first request on.
    store = request_log_store(hass, entry)
    saved = await async_restore_request_log(store, client)
    try:
        return await _async_start_entry(hass, entry, client, store, saved)
    except BaseException:
        # A setup that fails (cloud 5xx, no heaters yet) is retried by Home
        # Assistant every ~80 s, each time with a new client. Its requests
        # were spent all the same and must reach the next attempt's log.
        try:
            extras = {key: saved[key] for key in (STORE_EVENTS, STORE_PLANS) if saved and key in saved}
            await store.async_save({**client.export_log(), **extras})
        except Exception:  # noqa: BLE001 - never hide the real failure
            _LOGGER.warning("Could not save the Thermowatt request log after a failed setup", exc_info=True)
        raise


async def _async_start_entry(
    hass: HomeAssistant, entry: ConfigEntry, client: ThermowattClient, store: Store, saved: dict | None = None
) -> bool:
    data = entry.data

    def _connect() -> list[dict]:
        # Reuse the stored session when possible; a restart should not cost a
        # password login. Fall back to exactly one login if it is dead.
        if client.has_tokens:
            try:
                return client.list_devices()
            except ThermowattAuthError:
                _LOGGER.debug("Stored Thermowatt session is no longer valid")
        # Raises ThermowattAuthError (-> reauth) when no password is stored,
        # which is the normal case from v0.3.0 on.
        client.login()
        return client.list_devices()

    rate_limited: ThermowattRateLimitError | None = None
    try:
        devices = await hass.async_add_executor_job(_connect)
    except ThermowattAuthError as err:
        raise ConfigEntryAuthFailed(str(err)) from err
    except ThermowattRateLimitError as err:
        stored = entry.data.get(CONF_DEVICES)
        if not (stored and client.has_tokens):
            # Nothing to start with. Don't let HA's setup retry keep hammering
            # a rate-limited account; reauth puts the next try in the user's hands.
            _LOGGER.warning(
                "Thermowatt is rate limiting this account (%s). Polling is paused; "
                "wait for the lockout to clear, then re-authenticate from Devices & Services.",
                err,
            )
            raise ConfigEntryAuthFailed(str(err)) from err
        # The session is fine, only the quota is spent: start with the heaters
        # from the last successful setup and let the coordinator's backoff wait.
        _LOGGER.warning(
            "Thermowatt is rate limiting this account (%s); starting with the saved "
            "heater list and waiting before the first poll", err,
        )
        devices = stored
        rate_limited = err
    except ThermowattApiError as err:
        raise ConfigEntryNotReady(str(err)) from err
    finally:
        async_save_tokens(hass, entry, client)

    if CONF_PASSWORD in entry.data and client.has_tokens:
        # Older versions stored the password in plain text in
        # .storage/core.config_entries. Tokens are enough from here on; if the
        # session ever dies, the reauth flow asks for the password again.
        hass.config_entries.async_update_entry(
            entry, data={k: v for k, v in entry.data.items() if k != CONF_PASSWORD}
        )

    if len(devices) == 0:
        raise ConfigEntryNotReady("No heaters on this Thermowatt account (yet)")

    if rate_limited is None:
        heaters = [
            {"seriale": d["seriale"], "nome": d.get("nome", "Boiler"), "type": d.get("type")}
            for d in devices
            if d.get("seriale")
        ]
        if entry.data.get(CONF_DEVICES) != heaters:
            hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_DEVICES: heaters})

    coordinator = ThermowattCoordinator(hass, entry, client, devices, store)
    coordinator.restore_state(saved)
    if rate_limited is None:
        await coordinator.async_config_entry_first_refresh()
    else:
        coordinator.async_start_rate_limited(rate_limited)
    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN][entry.entry_id] = coordinator
    remove_listener = entry.add_update_listener(_async_update_listener)
    entry.async_on_unload(remove_listener)

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    # The weekly plan: read once now and again every few hours, started only
    # now that setup has succeeded, so a failed setup leaves no timer behind.
    # A failure here is kept in the plan's state, not raised.
    await coordinator.async_start_schedule_reads()
    return True


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload on a real change; ignore this integration's own token saves.

    Real changes: options (Configure), the account or app version
    (Reconfigure), or tokens the coordinator didn't write itself (a new
    session from Reconfigure or re-authentication). The flows leave the
    reload to this listener, as Home Assistant 2026.12 requires.
    """
    coordinator: ThermowattCoordinator | None = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if (
        coordinator is not None
        and coordinator.entry_snapshot == entry_snapshot(entry)
        and coordinator.persisted_tokens == stored_tokens(entry)
    ):
        return
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Stop polling, drop the Repairs notice and close the HTTP session."""
    if not await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        return False
    coordinator: ThermowattCoordinator = hass.data[DOMAIN].pop(entry.entry_id)
    coordinator.async_clear_issue()
    await coordinator.async_shutdown()
    await hass.async_add_executor_job(coordinator.client.session.close)
    return True


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Forget the saved request log when the entry is deleted."""
    await request_log_store(hass, entry).async_remove()
