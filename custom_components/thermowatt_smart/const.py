"""Shared names and numbers for the Thermowatt Smart integration."""
from typing import Final

DOMAIN: Final = "thermowatt_smart"

# The cloud service and the key every copy of the MyThermowatt app sends on
# login and token refresh. It identifies the app, not a user, so it isn't a
# secret of anyone's account.
BASE_URL: Final = "https://myapp-connectivity.com/api/v1"
API_KEY: Final = "YVjArWssxKH631jv1dnnWOTr6gijsSAGz7rQJ4hJoUNRffxYvbQaMbePBEZalena"

# App version reported to the cloud; stored per entry, changeable in Reconfigure.
CONF_APP_VERSION: Final = "app_version"
DEFAULT_APP_VERSION: Final = "3.16"  # MyThermowatt version as of 2026-11

# The vendor's daily request quota is undocumented. Other projects measured a
# "Daily request limit exceeded" rejection after ~469 requests in a UTC day,
# and two rejections in three days at 60 s polling (~1,500/day). The quota is
# per device (serial) and shared with the vendor's phone apps. Thermowatt
# support (11.12.2026): reading status more often than every 10 minutes is not
# justified, and excessive requests may be restricted. So 600 s is both the
# default and the floor: ~144 polls/day plus token refreshes. A saved value
# below it (older versions allowed 240 s) is raised to it when the entry loads.
CONF_POLL_INTERVAL = "poll_interval"
DEFAULT_POLL_INTERVAL = 600  # seconds
MIN_POLL_INTERVAL = 600
MAX_POLL_INTERVAL = 3600
# Backoff ceilings: transient errors / HTTP 429, and an exhausted daily quota
# (reset time unknown; one probe an hour costs at most 24 requests a day).
MAX_BACKOFF_INTERVAL = 900
QUOTA_BACKOFF_INTERVAL = 3600
# Request quota guard. The count is the "API requests (24 h)" sensor's: every
# request this integration attempted in the last 24 h, kept across restarts. It
# doesn't see what the app spends. Three steps, configurable in the options
# flow (warn < soft <= hard):
#   warn: a Repairs notice and a sensor attribute, nothing is refused;
#   soft: only the commands "auto" and "off" are still sent;
#   hard: no command at all, and status polls pause until the count is below
#         this number again (the oldest requests age out of the 24 h window).
# The numbers are not scaled by the heater count: whether the cloud counts per
# account or per device is not known, so they stay conservative, account-wide.
# The 24 h window is rolling. While polls are paused at the hard lock, one
# status read of one heater per QUOTA_PROBE_INTERVAL goes out (counted, never a
# command), so a reset on the cloud's side can be noticed.
CONF_QUOTA_WARN: Final = "quota_warn"
CONF_QUOTA_SOFT: Final = "quota_soft"
CONF_QUOTA_HARD: Final = "quota_hard"
# The defaults leave room for the phone apps, which spend from the same device
# quota and which this count can't see: at 600 s polling Home Assistant itself
# needs about 150 to 160 requests a day. Entries saved with other numbers keep
# them (nothing is migrated).
DEFAULT_QUOTA_WARN: Final = 200
DEFAULT_QUOTA_SOFT: Final = 230
DEFAULT_QUOTA_HARD: Final = 250
# What an entry that never stored its own numbers (made before 0.11.0) keeps
# using: the numbers it had been running with. Only new entries start on the
# defaults above, so an update never locks an existing install by surprise.
LEGACY_QUOTA_WARN: Final = 370
LEGACY_QUOTA_SOFT: Final = 390
LEGACY_QUOTA_HARD: Final = 400
# The hard limit can't be set lower than this. The hourly status probe and the
# reserve for a poll need room under it; with a tiny limit the log would stay
# above it for good and polling would never resume.
MIN_QUOTA_HARD: Final = 100
# The pause at the hard lock is at least this long and at most QUOTA_BACKOFF_INTERVAL;
# the margin is added so the oldest request really has aged out when polling resumes.
MIN_QUOTA_PAUSE: Final = 60
QUOTA_PROBE_INTERVAL: Final = 3600
QUOTA_RESUME_MARGIN: Final = 5

# The device reports a command with a delay (measured: 5 s after a mode change
# /status still showed the previous mode). After a command the displayed mode
# is held until this many seconds later, when one confirm poll reads the truth.
CONFIRM_POLL_DELAY: Final = 20

# Switching the heating element: Thermowatt support (11.12.2026) asks for no
# more than one switching event per 30 minutes per heater. A write command
# (operation mode, setpoint, holiday, weekly plan) starts an event when none is
# open; further write commands within COMMAND_GROUP_SECONDS of its start belong
# to the same event and go out at once (an automation that sets mode and
# setpoint two seconds apart). A later one before COMMAND_SPACING_SECONDS have
# passed since the start is held and sent when the spacing ends.
# The spacing is an option (minutes, owner decision 11.12.2026); the seconds
# below are its default.
CONF_COMMAND_SPACING_MINUTES: Final = "command_spacing_minutes"
DEFAULT_COMMAND_SPACING_MINUTES: Final = 30
MIN_COMMAND_SPACING_MINUTES: Final = 10
MAX_COMMAND_SPACING_MINUTES: Final = 60
COMMAND_SPACING_SECONDS: Final = DEFAULT_COMMAND_SPACING_MINUTES * 60
COMMAND_GROUP_SECONDS: Final = 120
# The request log is written to storage this many seconds after the last change.
REQUEST_LOG_SAVE_DELAY: Final = 30

# Keys under which tokens are persisted in the config entry, so a restart
# refreshes the session instead of sending a new password login.
CONF_ACCESS_TOKEN = "access_token"
CONF_REFRESH_TOKEN = "refresh_token"
CONF_DEVICE_UUID = "device_uuid"
# Heater list (serial, name, type) from the last successful /user-info, so a
# restart while rate limited can still set up and wait instead of reauth.
CONF_DEVICES = "devices"

# Cmd is a bit field: bit 0 = on, the other bits = mode family. The same
# family with bit 0 cleared means the heater is off (e.g. 8 = turned off from
# manual, 16 = from auto, 64 = from holiday; 8 and 16 seen on real heaters).
CMD_ON_BIT = 1
CMD_FAMILIES = {
    2: "eco",  # 3 when on
    8: "manual",  # 9 when on
    16: "auto",  # 17 when on
    64: "holiday",  # 65 when on
}
# Off, then the families in Cmd bit order: the order shown in the UI.
OPERATION_MODES = ["off", *CMD_FAMILIES.values()]

# Used only when /status lacks the heater's own T_set_min / T_set_max
# (20 / 70 on a Thermann Smart Electric). The default setpoint is what
# "manual" uses before any setpoint has been seen.
MIN_TEMP, MAX_TEMP = 20, 70

# Optional cap on the manual setpoint Home Assistant sends (options flow).
# Unset = the heater's own limit. It only limits commands from Home
# Assistant: the app and the heater's auto schedule are not affected.
CONF_MAX_SETPOINT: Final = "max_setpoint"

# Heating element power for the estimated energy sensor (options flow).
# Thermann's electric models commonly use a 3.6 kW element.
CONF_ELEMENT_KW: Final = "element_kw"
DEFAULT_ELEMENT_KW: Final = 3.6

# The weekly plan is read once at start, after every write, then at most this
# often (seconds); a failed read is retried no sooner than the retry interval.
# Each read is one counted request (kind "schedule").
SCHEDULE_REFRESH_INTERVAL: Final = 6 * 3600
SCHEDULE_RETRY_INTERVAL: Final = 1800
# After a change that moved Tcomfort but could not write the plan, the plan is
# read again this soon (seconds) to show what the heater really has.
SCHEDULE_PARTIAL_RECHECK_DELAY: Final = 180

# Holiday ("away") mode. Choosing the "holiday" operation mode sets it for this
# many days (options flow); the set_holiday service takes an end date, at most
# MAX_HOLIDAY_DAYS ahead. The heater returns to its schedule on its own after
# the end date. The cloud only takes whole days.
CONF_HOLIDAY_DAYS: Final = "holiday_days"
DEFAULT_HOLIDAY_DAYS: Final = 14
MIN_HOLIDAY_DAYS: Final = 1
MAX_HOLIDAY_DAYS: Final = 60
