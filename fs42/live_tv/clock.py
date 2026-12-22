"""Authoritative host wall clock for the existing local-time schedule."""

from dataclasses import dataclass
from datetime import datetime, tzinfo
import time
from typing import Callable


@dataclass(frozen=True)
class ClockReading:
    """One UTC instant and its matching naive server-local schedule time."""

    server_time_ms: int
    schedule_time: datetime


class ServerClock:
    """Sample the OS wall clock, never a browser clock or an elapsed timer.

    Production uses the host timezone, just like datetime.now() in the
    existing scheduler. The optional timezone and time source are internal
    injection points for deterministic tests, not viewer-configurable values.
    """

    def __init__(self, time_ns: Callable[[], int] | None = None,
                 schedule_timezone: tzinfo | None = None):
        self._time_ns = time_ns if time_ns is not None else time.time_ns
        self._timezone = schedule_timezone

    def now(self) -> ClockReading:
        # Quantize once; avoid float rounding near millisecond boundaries.
        return self.at_epoch_ms(self._time_ns() // 1_000_000)

    def at_epoch_ms(self, epoch_ms: int) -> ClockReading:
        """Convert an internal epoch instant without resampling the clock."""
        seconds, milliseconds = divmod(epoch_ms, 1000)
        local = datetime.fromtimestamp(seconds, tz=self._timezone)
        # Preserve fold during the repeated DST hour, but the persisted
        # Liquid schedule is naive wall time and cannot differentiate folds.
        schedule_time = local.replace(tzinfo=None, microsecond=milliseconds * 1000)
        return ClockReading(epoch_ms, schedule_time)
