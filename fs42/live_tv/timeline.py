"""Internal UTC timing windows for the shared Liquid play point.

No media inspection, delivery, session state, or new schedule selection.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
import math
from typing import TYPE_CHECKING

from .clock import ClockReading, ServerClock

if TYPE_CHECKING:
    from .playback import ScheduledLookup

# Real host timezone transitions are separated by much more than an hour.
# Probe hourly, then binary-search a detected discontinuity to the millisecond.
_SCAN_MS = 3_600_000
_EPOCH = datetime(1970, 1, 1)


class TimelineError(ValueError):
    """The existing plan cannot produce a consistent playable timing window."""


@dataclass(frozen=True)
class PlaybackTiming:
    program_start_ms: int
    program_end_ms: int
    entry_start_ms: int
    entry_end_ms: int
    source_offset_ms: int
    live_offset_ms: int
    valid_until_ms: int
    source_end_ms: int

    @property
    def source_seek_ms(self) -> int:
        return self.source_offset_ms + self.live_offset_ms

    @property
    def remaining_media_ms(self) -> int:
        """Playable source duration at the sampled instant, not file length."""
        return max(0, self.source_end_ms - self.source_seek_ms)


def _microseconds(delta: timedelta) -> int:
    return (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds


def _ceil_ms(delta: timedelta) -> int:
    return -(-_microseconds(delta) // 1000)


def _duration(seconds, *, positive=False):
    if (isinstance(seconds, bool) or not isinstance(seconds, (int, float))
            or not math.isfinite(seconds) or seconds < 0
            or (positive and seconds == 0)):
        raise TimelineError("Invalid planned duration or source offset.")
    try:
        return timedelta(seconds=seconds)
    except OverflowError as exc:
        raise TimelineError("Planned duration exceeds datetime range.") from exc


def _offset_us(clock: ServerClock, epoch_ms: int) -> int:
    local = clock.at_epoch_ms(epoch_ms).schedule_time
    return _microseconds(local - _EPOCH) - epoch_ms * 1000


def _offset_edge(clock, anchor_ms, target_ms, offset, direction):
    """Return the boundary of the current constant-offset interval.

    Going forwards the result is the first different-offset millisecond;
    backwards it is the first current-offset millisecond.
    """
    current = anchor_ms
    while current != target_ms:
        probe = (min(current + _SCAN_MS, target_ms) if direction > 0
                 else max(current - _SCAN_MS, target_ms))
        if _offset_us(clock, probe) != offset:
            low, high = sorted((current, probe))
            while high - low > 1:
                mid = (low + high) // 2
                known = _offset_us(clock, mid) == offset
                if direction > 0:
                    if known:
                        low = mid
                    else:
                        high = mid
                else:
                    if known:
                        high = mid
                    else:
                        low = mid
            return high
        current = probe
    return target_ms


def _slice(clock, reading, start, end):
    """Project the local window onto the current constant-offset occurrence."""
    now = reading.server_time_ms
    local = reading.schedule_time
    if not start <= local < end:
        raise TimelineError("Current time is outside the planned interval.")
    offset = _microseconds(local - _EPOCH) - now * 1000
    left = now + _ceil_ms(start - local)
    right = now + _ceil_ms(end - local)
    return (_offset_edge(clock, now, left, offset, -1),
            _offset_edge(clock, now, right, offset, 1))


def _program_window(clock, reading, start, end):
    """Expand adjacent slices while the same wall-clock program is active."""
    left, right = _slice(clock, reading, start, end)
    # A DST jump can leave the program unchanged even as its media seek jumps.
    # Program bounds describe its contiguous occurrence; the entry expiry below
    # still forces a fresh seek at any offset discontinuity.
    while True:
        previous = clock.at_epoch_ms(left - 1)
        if not start <= previous.schedule_time < end:
            break
        earlier, _ = _slice(clock, previous, start, end)
        if earlier >= left:
            raise TimelineError("Cannot resolve program start.")
        left = earlier
    while True:
        following = clock.at_epoch_ms(right)
        if not start <= following.schedule_time < end:
            break
        _, later = _slice(clock, following, start, end)
        if later <= right:
            raise TimelineError("Cannot resolve program end.")
        right = later
    return left, right


def resolve_timing(lookup: "ScheduledLookup", reading: ClockReading,
                   clock: ServerClock) -> PlaybackTiming | None:
    """Use the selected shared entry and the original live clock sample.

    A gap or inclusive-only block endpoint produces no timing. A malformed
    plan raises TimelineError; recovery and delivery belong to later tasks.
    """
    block, point, entry = lookup.block, lookup.point, lookup.entry
    if block is None or point is None or entry is None:
        return None
    when = reading.schedule_time
    if not block.start_time <= when < block.end_time:
        return None

    try:
        if point.plan is block.plan:
            # Match the physical player's sequential timedelta arithmetic,
            # including sub-second planned durations, without reselecting it.
            start = block.start_time
            for prior in block.plan[:point.index]:
                start += _duration(prior.duration)
        else:
            # The shared query emits a fresh, zero-offset BRB entry for the
            # unfilled tail of a block. Its effective start is this lookup.
            if len(point.plan) != 1 or point.index != 0 or point.offset != 0:
                raise TimelineError("Unrecognized effective plan.")
            start = when
        end = min(start + _duration(entry.duration, positive=True), block.end_time)
        if not start <= when < end:
            raise TimelineError("Selected play point lies outside its planned entry.")
        live = when - start
        if live != _duration(point.offset):
            raise TimelineError("Shared play point offset disagrees with its plan.")
        source_offset = _duration(entry.skip)
        source_offset_ms = _microseconds(source_offset) // 1000
        live_offset_ms = _microseconds(live) // 1000
        program_start, program_end = _program_window(clock, reading, block.start_time, block.end_time)
        entry_start, entry_end = _slice(clock, reading, start, end)
        # Do not expose media past the original clip/block boundary or this
        # UTC slice. Round the source limit down even when the epoch window
        # rounds up at a fractional wall-clock boundary.
        source_end_ms = min(
            _microseconds(source_offset + (end - start)) // 1000,
            source_offset_ms + live_offset_ms + entry_end - reading.server_time_ms,
        )
    except OverflowError as exc:
        raise TimelineError("Planned interval exceeds datetime range.") from exc

    return PlaybackTiming(program_start, program_end, entry_start, entry_end,
                          source_offset_ms, live_offset_ms, entry_end, source_end_ms)
