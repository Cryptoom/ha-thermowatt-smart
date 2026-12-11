"""The request quota guard: thresholds and what each level allows.

Pure logic with no Home Assistant imports, so it can be tested on its own.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .const import (
    CONF_QUOTA_HARD,
    CONF_QUOTA_SOFT,
    CONF_QUOTA_WARN,
    DEFAULT_QUOTA_HARD,
    DEFAULT_QUOTA_SOFT,
    DEFAULT_QUOTA_WARN,
    LEGACY_QUOTA_HARD,
    LEGACY_QUOTA_SOFT,
    LEGACY_QUOTA_WARN,
    MIN_QUOTA_HARD,
)

LEVEL_OK = "ok"
LEVEL_WARN = "warn"
LEVEL_SOFT = "soft"
LEVEL_HARD = "hard"

# The only commands still sent at the soft lock: they put the heater back on
# its schedule or switch it off, which is what saves energy and needs nothing
# more from the cloud. Everything else (eco, manual, holiday, a temperature)
# waits.
SOFT_LOCK_COMMANDS = frozenset({"auto", "off"})


def thresholds_valid(warn: Any, soft: Any, hard: Any) -> bool:
    """warn < soft <= hard, whole numbers; warn at least 1, hard at least MIN_QUOTA_HARD."""
    numbers = (warn, soft, hard)
    if not all(isinstance(n, int) and not isinstance(n, bool) for n in numbers):
        return False
    return 1 <= warn < soft <= hard and hard >= MIN_QUOTA_HARD


@dataclass(frozen=True)
class QuotaThresholds:
    """Request counts (24 h) at which the guard steps up."""

    warn: int = DEFAULT_QUOTA_WARN
    soft: int = DEFAULT_QUOTA_SOFT
    hard: int = DEFAULT_QUOTA_HARD

    def level(self, sent: int) -> str:
        if sent >= self.hard:
            return LEVEL_HARD
        if sent >= self.soft:
            return LEVEL_SOFT
        if sent >= self.warn:
            return LEVEL_WARN
        return LEVEL_OK


def _whole(value: Any) -> Any:
    """4.0 -> 4 (a stored number may come back as a float); anything else unchanged."""
    return int(value) if isinstance(value, float) and value.is_integer() else value


def new_entry_options() -> dict[str, int]:
    """The thresholds a new entry is created with (stored, so they stay what the user saw)."""
    return {CONF_QUOTA_WARN: DEFAULT_QUOTA_WARN, CONF_QUOTA_SOFT: DEFAULT_QUOTA_SOFT, CONF_QUOTA_HARD: DEFAULT_QUOTA_HARD}


def thresholds_from_options(options: Any) -> QuotaThresholds:
    """The saved thresholds; the numbers older entries ran with if none are saved or they are inconsistent.

    The new defaults only apply to entries created with them (see
    new_entry_options): an entry from before 0.11.0 never stored its numbers
    and must not end up at a hard lock because the defaults were lowered.
    """
    warn, soft, hard = (
        _whole(options.get(key)) for key in (CONF_QUOTA_WARN, CONF_QUOTA_SOFT, CONF_QUOTA_HARD)
    )
    if not thresholds_valid(warn, soft, hard):
        return QuotaThresholds(LEGACY_QUOTA_WARN, LEGACY_QUOTA_SOFT, LEGACY_QUOTA_HARD)
    return QuotaThresholds(warn, soft, hard)


def command_refusal(level: str, command: str, sent: int, limits: QuotaThresholds) -> str | None:
    """Why a command may not be sent at this level, or None if it may."""
    if level == LEVEL_HARD:
        return (
            f"{sent} requests went to Thermowatt in the last 24 hours, at the hard limit "
            f"of {limits.hard}; all commands and status polls are paused until the count "
            "drops again. Use the app if it can't wait."
        )
    if level == LEVEL_SOFT and command not in SOFT_LOCK_COMMANDS:
        return (
            f"{sent} requests went to Thermowatt in the last 24 hours, past the soft limit "
            f"of {limits.soft}; only the commands auto and off are sent now so status "
            "updates keep working. Try later or use the app."
        )
    return None
