"""A write command held back until the command spacing ends.

Pure data with no Home Assistant imports, so it can be tested on its own.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass


@dataclass
class DeferredCommand:
    """What the coordinator sends when the spacing of a heater's switching events has ended."""

    command: str  # the name the quota guard knows it by ("auto", "temperature", ...)
    func: Callable | None  # None for a plan change: the coordinator writes the plan itself
    args: tuple
    changes: dict[str, str]  # what the entity shows meanwhile
    after_send: Callable[[], None] | None = None
    # The set_schedule calls held so far (ScheduleRequest, in call order), merged into one plan write.
    schedule: tuple | None = None
