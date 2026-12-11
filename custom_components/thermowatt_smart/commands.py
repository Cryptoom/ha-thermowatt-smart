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
    func: Callable
    args: tuple
    changes: dict[str, str]  # what the entity shows meanwhile
    after_send: Callable[[], None] | None = None
