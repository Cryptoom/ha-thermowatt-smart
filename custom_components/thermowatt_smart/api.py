"""Talks to Thermowatt's cloud service, the one behind the MyThermowatt app.

There is no published API: addresses, headers and field names are the ones
the app uses. Every method blocks (it uses `requests`), so Home Assistant
code calls them through `hass.async_add_executor_job`.

Rate-limit safety rules this client follows:
- It never sends a password login on its own. `login()` is only called
  explicitly (setup / config flow / reauth). A 401 during normal use triggers
  at most one token refresh; if that fails, ThermowattAuthError is raised and
  the caller must stop polling.
- Quota exhaustion raises ThermowattRateLimitError so the caller can back
  off. The API reports it either as HTTP 429 or, more often, as HTTP 200 with
  {"success": false, "error": "Daily request limit exceeded"}, so every 200
  body is checked too. Any other `success: false` body is a failure.
- A heater that dropped off Wi-Fi makes /status answer 200 with {"success":
  false, "error": "Water heater not found, check the Wi-Fi connection"}. That
  is not a cloud fault: it raises ThermowattDeviceOfflineError so the caller
  can show the heater as offline and keep its normal polling rhythm.
- The request log (what the 24 h counter and the quota guard read) can be
  exported and loaded again, so it survives a Home Assistant restart.
- The access token lasts about 30 minutes. When it is a JWT with an `exp`
  claim, it is refreshed shortly before it expires instead of after a 401:
  two requests (refresh + poll) instead of three (failed poll + refresh +
  retried poll). The 401 path stays as the fallback.
"""
from __future__ import annotations

import base64
from collections import deque
import datetime
import json
import logging
import math
import threading
import time
from typing import Any, Callable

import requests

from .const import API_KEY, BASE_URL, DEFAULT_HOLIDAY_DAYS
from .schedule import validate_payload

_LOGGER = logging.getLogger(__name__)

_TIMEOUT = 15
# Modes switched with a bodyless POST; manual and holiday carry a body.
_BARE_MODE_ENDPOINTS = {"eco": "/eco", "auto": "/auto", "off": "/off"}
# How the app identifies itself; the version is added per client.
_APP_IDENTITY = {"app": "MyThermowatt", "platform": "iOS", "lang": "en"}

# Request kinds counted for the "API requests (24 h)" sensor.
REQUEST_KINDS = ("status", "token_renewal", "login", "command", "device_list", "schedule")
_DAY = 86400


def _request_kind(method: str, url: str) -> str:
    endpoint = url.rsplit("/", 1)[-1]
    if endpoint == "status":
        return "status"
    if endpoint == "refresh":
        return "token_renewal"
    if endpoint == "login":
        return "login"
    if endpoint == "user-info":
        return "device_list"
    if endpoint == "raw-temperatures":
        return "schedule"  # the weekly plan, read or written
    return "command" if method == "POST" else "device_list"


# Never refresh early more than once per this many seconds, whatever the token
# says (guards against a wrong clock or an odd `exp`).
_MIN_EARLY_REFRESH_SPACING = 600

# How many HTTP 5xx replies to /refresh in a row count as a passing cloud
# fault before the session counts as lost. Only a good status reading refills
# it (the heater list read at setup does not), so it is zero until this
# client has polled successfully: after a restart with a dead session Home
# Assistant asks for sign-in at once instead of retrying setup (and spending
# requests) for as long as the fault lasts. An early refresh and the refresh
# after a 401 both count, so a dead session is given up after about 4 polls.
_REFRESH_SERVER_ERROR_BUDGET = 8


def _jwt_expiry(token: str | None) -> float | None:
    """The `exp` (Unix time) of a JWT, read without verifying it; else None."""
    if not token or token.count(".") != 2:
        return None
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        exp = json.loads(base64.urlsafe_b64decode(payload)).get("exp")
    except (ValueError, TypeError, AttributeError):
        return None
    if isinstance(exp, bool) or not isinstance(exp, (int, float)) or not math.isfinite(exp):
        return None
    return float(exp)


class ThermowattApiError(Exception):
    """The cloud refused a request, answered with an error, or couldn't be reached."""


class ThermowattUncertainError(ThermowattApiError):
    """The request may have reached the heater and taken effect: no answer (network, timeout), a 5xx, or an unreadable reply.

    Every other error means the cloud clearly did nothing with the request.
    """


class ThermowattAuthError(ThermowattApiError):
    """Credentials/tokens rejected. Polling must stop until the user re-authenticates."""


class ThermowattDeviceOfflineError(ThermowattApiError):
    """The cloud answered, but this heater is not connected to it (Wi-Fi down)."""


class ThermowattRateLimitError(ThermowattApiError):
    """HTTP 429, or a 200 body saying the daily request limit is exceeded."""

    def __init__(self, message: str, retry_after: float | None = None, daily: bool = False) -> None:
        super().__init__(message)
        self.retry_after = retry_after
        # True for the "Daily request limit exceeded" quota (reset time unknown).
        self.daily = daily


def _body_error(resp: requests.Response) -> str | None:
    """The error a 200 response carries in its body, or None if it's a success.

    Some command endpoints reply with an empty or non-JSON body; that is fine.
    """
    try:
        body = resp.json()
    except ValueError:
        return None
    if not isinstance(body, dict):
        return None
    if body.get("success") is False or body.get("error"):
        return str(body.get("error") or "unsuccessful response")
    return None


def _is_quota_error(error: str) -> bool:
    return "limit exceeded" in error.lower()


def _is_offline_error(error: str) -> bool:
    return "water heater not found" in error.lower()


def _retry_after(resp: requests.Response) -> float | None:
    value = resp.headers.get("Retry-After")
    if value is None:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        return None


class ThermowattClient:
    """One Thermowatt account: its session tokens and the requests made with them."""

    def __init__(
        self,
        email: str,
        password: str | None,
        device_uuid: str,
        app_version: str,
        access_token: str | None = None,
        refresh_token: str | None = None,
    ) -> None:
        self._email, self._password = email, password
        # The app sends a per-install ID with every login; we keep one per entry.
        self._device_uuid = device_uuid
        # Sent as the app version; the cloud may refuse logins from old ones.
        self._app_version = app_version
        self._access_token, self._refresh_token = access_token, refresh_token
        # One HTTP session for all calls keeps connections (and any cookies
        # the service sets) alive. Its default headers stay empty: each call
        # passes its own, so worker threads never share mutable header state.
        self.session = requests.Session()
        # Serialises requests so a poll and a user command can't both hit a
        # 401 and race to refresh the same refresh token.
        self._lock = threading.Lock()
        # Refresh this many seconds before the token expires. The coordinator
        # sets it to a bit more than the poll interval, so at least one poll
        # lands inside the window.
        self.refresh_margin: float = 120
        self._last_early_refresh: float = 0.0
        self._refresh_fault_budget = 0  # see _REFRESH_SERVER_ERROR_BUDGET
        # (time, kind) of every request attempted in the last 24 h. Counted
        # before sending, so attempts that failed in transit are included.
        # In memory only: it restarts with Home Assistant (see counting_since).
        self._sent: deque[tuple[float, str]] = deque()
        self._sent_lock = threading.Lock()  # read from the event loop, written from workers
        self.counting_since: float = time.time()
        # Called (from the worker thread) after every counted request, so the
        # owner can save the log. Must not raise into the request; if it does
        # the error is only logged.
        self.on_request: Callable[[], None] | None = None
        # How far ahead the "holiday" operation mode ends, and what "today" is
        # (the coordinator sets both: Home Assistant's own time zone, the options).
        self.holiday_days: int = DEFAULT_HOLIDAY_DAYS
        self.today: Callable[[], datetime.date] = datetime.date.today

    # ------------------------------------------------------------------ tokens

    @property
    def tokens(self) -> tuple[str | None, str | None]:
        return self._access_token, self._refresh_token

    @property
    def has_tokens(self) -> bool:
        return bool(self._access_token and self._refresh_token)

    def _base_headers(self, *, api_key: bool = False, serial: str | None = None) -> dict[str, str]:
        headers = {**_APP_IDENTITY, "version": self._app_version}
        if self._access_token:
            headers["Authorization"] = f"Bearer {self._access_token}"
        if api_key:
            headers["x-api-key"] = API_KEY
        if serial:
            headers["seriale"] = serial
        return headers

    def _prune_sent(self, now: float) -> None:
        """Drop entries older than 24 h; stamps from the future count as now.

        A clock that ran backwards must not leave entries in the future that
        never age out. The log is sorted, so only its tail can be affected.
        Caller holds _sent_lock.
        """
        while self._sent and self._sent[0][0] <= now - _DAY:
            self._sent.popleft()
        index = len(self._sent) - 1
        while index >= 0 and self._sent[index][0] > now:
            self._sent[index] = (now, self._sent[index][1])
            index -= 1

    def request_counts(self) -> dict[str, int]:
        """Requests attempted in the last 24 h, by kind, plus "total"."""
        with self._sent_lock:
            self._prune_sent(time.time())
            kinds = [kind for _, kind in self._sent]
        counts = dict.fromkeys(REQUEST_KINDS, 0)
        for kind in kinds:
            counts[kind] = counts.get(kind, 0) + 1
        counts["total"] = sum(counts.values())
        return counts

    def export_log(self) -> dict[str, Any]:
        """The request log as plain JSON data, for storage."""
        with self._sent_lock:
            self._prune_sent(time.time())
            return {
                "counting_since": self.counting_since,
                "sent": [[stamp, kind] for stamp, kind in self._sent],
            }

    def load_log(self, saved: Any, now: float | None = None) -> None:
        """Merge a log from `export_log` into this one. Damaged data is ignored.

        Entries older than 24 h are dropped; entries from the future count as now.
        """
        if not isinstance(saved, dict):
            return
        now = time.time() if now is None else now
        loaded: list[tuple[float, str]] = []
        entries = saved.get("sent")
        for entry in entries if isinstance(entries, list) else []:
            if not isinstance(entry, (list, tuple)) or len(entry) != 2:
                continue
            stamp, kind = entry
            if isinstance(stamp, bool) or not isinstance(stamp, (int, float)) or not math.isfinite(stamp):
                continue
            if not isinstance(kind, str) or stamp <= now - _DAY:
                continue
            # A stamp from the future (the clock was set back since it was
            # written) still counts: as a request made just now.
            loaded.append((min(float(stamp), now), kind))
        since = saved.get("counting_since")
        with self._sent_lock:
            self._sent = deque(sorted([*self._sent, *loaded], key=lambda item: item[0]))
            self._prune_sent(now)
            if (
                isinstance(since, (int, float)) and not isinstance(since, bool)
                and math.isfinite(since) and since <= now
            ):
                self.counting_since = min(self.counting_since, float(since))

    def seconds_until_below(self, limit: int, now: float | None = None) -> float:
        """How long until fewer than `limit` requests are inside the 24 h window.

        0 if that is already so. Used to pause polling at the hard lock.
        """
        now = time.time() if now is None else now
        with self._sent_lock:
            self._prune_sent(now)
            excess = len(self._sent) - limit
            if excess < 0:
                return 0.0
            # The (excess + 1) oldest entries must age out; the newest of them decides.
            return max(0.0, self._sent[excess][0] + _DAY - now)

    def _send(self, method: str, url: str, headers: dict[str, str], **kwargs) -> requests.Response:
        # One call here is one counted request. If the cloud ever answered with
        # a redirect that `requests` follows, the extra hop is not counted.
        now = time.time()
        with self._sent_lock:
            # Also clamps stamps from the future, so the log stays in time order.
            self._prune_sent(now)
            self._sent.append((now, _request_kind(method, url)))
        if self.on_request is not None:
            try:
                self.on_request()
            except Exception:  # noqa: BLE001 - saving the log must never fail a request
                _LOGGER.debug("Request log save hook failed", exc_info=True)
        try:
            return self.session.request(method, url, headers=headers, verify=True, timeout=_TIMEOUT, **kwargs)
        except requests.RequestException as err:
            raise ThermowattUncertainError(f"Network error calling {url}: {err}") from err

    @staticmethod
    def _parse_tokens(resp: requests.Response) -> tuple[str, str]:
        tokens = resp.json()["result"]
        return tokens["accessToken"], tokens["refreshToken"]

    # ------------------------------------------------------------------ auth

    def login(self) -> None:
        """Password login. Only call this from setup, config flow or reauth."""
        if not self._password:
            raise ThermowattAuthError("No password available; re-authentication required")
        with self._lock:
            credentials = dict(username=self._email, password=self._password, device_id=self._device_uuid)
            resp = self._send("POST", f"{BASE_URL}/login", self._base_headers(api_key=True), json=credentials)

            if resp.status_code == 429:
                raise ThermowattRateLimitError("Login rate limited (HTTP 429)", _retry_after(resp))
            if resp.status_code == 200 and (error := _body_error(resp)):
                if _is_quota_error(error):
                    raise ThermowattRateLimitError(f"Login refused: {error}", daily=True)
                raise ThermowattAuthError(f"Login refused: {error}")
            if resp.status_code in (400, 401, 403):
                hint = "check the email and password, and the app version set for this account"
                raise ThermowattAuthError(f"Login rejected (HTTP {resp.status_code}): {hint}")
            if resp.status_code != 200:
                raise ThermowattApiError(f"Login failed with HTTP {resp.status_code}")
            self._store_tokens(resp, on_error=ThermowattApiError)

    def _refresh_locked(self) -> bool:
        """Try to refresh the access token once. Caller must hold the lock."""
        if self._refresh_token is None or self._refresh_token == "":
            return False
        body = dict(username=self._email, refreshToken=self._refresh_token)
        resp = self._send("POST", f"{BASE_URL}/refresh", self._base_headers(api_key=True), json=body)
        if resp.status_code == 429:
            raise ThermowattRateLimitError("Token refresh rate limited (HTTP 429)", _retry_after(resp))
        if resp.status_code == 200 and (error := _body_error(resp)):
            if _is_quota_error(error):
                raise ThermowattRateLimitError(f"Token refresh refused: {error}", daily=True)
            _LOGGER.debug("Token refresh refused: %s", error)
            return False
        if resp.status_code == 200:
            return self._store_tokens(resp, on_error=None)
        if resp.status_code >= 500 and self._refresh_fault_budget > 0:
            # The cloud is failing, not rejecting the session: a transient
            # error like a network failure, so the caller backs off and
            # retries instead of asking the user to sign in again.
            self._refresh_fault_budget -= 1
            raise ThermowattApiError(f"Token refresh failed: HTTP {resp.status_code}")
        _LOGGER.debug("Token refresh failed: HTTP %s", resp.status_code)
        return False

    def _store_tokens(self, resp: requests.Response, on_error: type[Exception] | None) -> bool:
        """Keep the tokens a login/refresh reply carries.

        A reply without them raises `on_error`, or returns False when it's None.
        """
        try:
            self._access_token, self._refresh_token = self._parse_tokens(resp)
        except (KeyError, ValueError, TypeError) as err:
            if on_error is None:
                return False
            raise on_error(f"Login reply without tokens: {err}") from err
        return True

    # ------------------------------------------------------------------ requests

    def _refresh_early_locked(self) -> None:
        """Refresh before expiry if the token says it's due. Caller holds the lock.

        A failed refresh is not fatal: the request goes ahead with the current
        token and the 401 path handles it. A rate limit propagates, so nothing
        more is sent while the quota is exhausted.
        """
        expiry = _jwt_expiry(self._access_token)
        if expiry is None:
            return
        now = time.time()
        if expiry - now > self.refresh_margin:
            return
        if now - self._last_early_refresh < _MIN_EARLY_REFRESH_SPACING:
            return
        self._last_early_refresh = now
        try:
            refreshed = self._refresh_locked()
        except ThermowattRateLimitError:
            raise
        except ThermowattApiError as err:
            # Network or server trouble; the current token is still valid.
            _LOGGER.debug("Early token refresh failed (%s); continuing with the current token", err)
            return
        if refreshed:
            _LOGGER.debug("Refreshed the access token %.0f s before it expired", expiry - now)
        else:
            _LOGGER.debug("Early token refresh failed; continuing with the current token")

    def _request(self, method: str, endpoint: str, *, serial: str | None = None, **kwargs: Any) -> requests.Response:
        """A request with the session token (and serial header); errors raise."""
        url = BASE_URL + endpoint
        extra_headers = kwargs.pop("headers", None) or {}

        with self._lock:
            if not self.has_tokens:
                raise ThermowattAuthError("Not logged in")

            self._refresh_early_locked()

            resp = self._send(method, url, {**self._base_headers(serial=serial), **extra_headers}, **kwargs)

            if resp.status_code == 401:
                # One refresh, one retry. Never fall back to a password login
                # here: a loop of logins is what gets accounts locked.
                if not self._refresh_locked():
                    raise ThermowattAuthError("Session expired and token refresh failed")
                resp = self._send(method, url, {**self._base_headers(serial=serial), **extra_headers}, **kwargs)
                if resp.status_code == 401:
                    raise ThermowattAuthError("Still unauthorised after token refresh")

        if resp.status_code == 429:
            raise ThermowattRateLimitError(f"{method} {endpoint} rate limited (HTTP 429)", _retry_after(resp))
        if resp.status_code != 200:
            message = f"{method} {endpoint} failed: HTTP {resp.status_code}"
            if 400 <= resp.status_code < 500:
                raise ThermowattApiError(message)  # a clear rejection
            raise ThermowattUncertainError(message)
        if error := _body_error(resp):
            if _is_quota_error(error):
                raise ThermowattRateLimitError(f"{method} {endpoint} refused: {error}", daily=True)
            if _is_offline_error(error):
                raise ThermowattDeviceOfflineError(f"{method} {endpoint}: {error}")
            raise ThermowattApiError(f"{method} {endpoint} refused: {error}")
        return resp

    @staticmethod
    def _result(resp: requests.Response) -> Any:
        try:
            body = resp.json()
        except ValueError as err:
            raise ThermowattUncertainError(f"Invalid JSON from {resp.url}") from err
        return body.get("result", {}) if isinstance(body, dict) else {}

    def list_devices(self) -> list[dict[str, Any]]:
        """The heaters this account can see (its own and ones shared with it)."""
        result = self._result(self._request("GET", "/user-info"))
        return result.get("termostati", []) if isinstance(result, dict) else []

    def get_status(self, serial: str) -> dict[str, Any]:
        result = self._result(self._request("GET", "/status", serial=serial))
        # An empty or partial result is not a reading; never show it as one.
        if not isinstance(result, dict) or "T_Avg" not in result:
            raise ThermowattApiError(f"/status for {serial} returned no readings")
        with self._lock:
            self._refresh_fault_budget = _REFRESH_SERVER_ERROR_BUDGET
        return result

    def set_temperature(self, serial: str, temp_c: int) -> None:
        """Manual mode at this temperature (the only way the API sets one)."""
        self._request("POST", "/manual", serial=serial, json={"T_SetPoint": temp_c})

    def set_holiday(self, serial: str, end_date: datetime.date) -> None:
        """Holiday mode until this date (whole days; the app sends the date as YYYY-MM-DD)."""
        self._request("POST", "/holiday", serial=serial, json={"end_date": end_date.isoformat()})

    def set_mode(self, serial: str, mode: str, current_setpoint: int | None = None) -> None:
        """Switch modes the way the app's mode buttons do.

        Manual needs a temperature, so it gets the last manual setpoint;
        without one it is refused rather than guessed.
        Holiday needs an end date; it is set `holiday_days` ahead (the
        heater returns to its schedule then). The others are bare
        POSTs (the app sends them with an empty text body).
        """
        if mode == "manual":
            if current_setpoint is None:
                raise ValueError("Manual mode needs a setpoint")
            self.set_temperature(serial, current_setpoint)
            return
        if mode == "holiday":
            self.set_holiday(serial, self.today() + datetime.timedelta(days=self.holiday_days))
            return
        if mode not in _BARE_MODE_ENDPOINTS:
            raise ValueError(f"Not a Thermowatt mode: {mode!r}")
        self._request(
            "POST", _BARE_MODE_ENDPOINTS[mode], serial=serial,
            headers={"Content-Type": "text/plain"}, data="",
        )

    def get_schedule(self, serial: str) -> dict[str, Any]:
        """The raw weekly plan: Time_prg and DayPrg_0 to DayPrg_6.

        That DayPrg_0 is Monday is an unverified assumption (see schedule.py).

        Whether it is a usable plan is for `schedule.parse_plan` to say; after
        an offline phase the cloud has answered with empty days.
        """
        result = self._result(self._request("GET", "/auto/raw-temperatures", serial=serial))
        return result if isinstance(result, dict) else {}

    def set_schedule(self, serial: str, payload: dict[str, str]) -> None:
        """Write the whole weekly plan (the API takes all seven days at once).

        Refuses before any request unless every day is exactly 48 digits: an
        empty or short plan in the cloud would switch the schedule off.
        """
        validate_payload(payload)
        result = self._result(self._request("POST", "/auto/raw-temperatures", serial=serial, json=dict(payload)))
        if result is False:
            raise ThermowattApiError(f"The heater {serial} refused the new schedule")

    def set_tcomfort(self, serial: str, temp_c: int) -> None:
        """The temperature auto mode holds outside its heating windows (the app's "Tcomfort AUTO")."""
        self._request("POST", "/tcomfort", serial=serial, json={"tcomfort": int(temp_c)})
