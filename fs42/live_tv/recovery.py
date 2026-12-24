"""Bounded, request-only access to the existing shared schedule worker."""

import logging
from dataclasses import dataclass
import threading
import time

from fs42.live_schedule_agent import LiveScheduleAgent

# Poll the schedule as often as needed, but don't flood the worker queue.
# The worker separately enforces its original ten-minute build cooldown.
REQUEST_INTERVAL = 5


# Recovery attempts are bounded independently of schedule generation.
RECOVERY_REASONS = frozenset({"buffering", "media_error", "stale_plan", "ended", "retry"})
RECOVERY_DELIVERIES = frozenset({"hls", "progressive"})
RECOVERY_IDLE_SECONDS = 60


@dataclass(frozen=True)
class RecoveryPermit:
    attempt: int
    retry_after_ms: int


class RecoveryBusy(Exception):
    def __init__(self, retry_after_ms):
        self.retry_after_ms = retry_after_ms


class MediaRecoveryGate:
    """Bound recovery work per viewer and globally; never evict active permits."""
    def __init__(self, clock=time.monotonic, max_viewers=256, max_inflight=2):
        if min(max_viewers, max_inflight) < 1:
            raise ValueError("Invalid recovery limits")
        self._clock = clock
        self._max_viewers = max_viewers
        self._max_inflight = max_inflight
        self._lock = threading.Lock()
        self._entries = {}
        self._active = set()

    def begin(self, viewer_id):
        with self._lock:
            now = self._clock()
            self._entries = {key: entry for key, entry in self._entries.items()
                             if key in self._active or now - entry[0] < RECOVERY_IDLE_SECONDS}
            if viewer_id in self._active or len(self._active) >= self._max_inflight:
                raise RecoveryBusy(1000)
            previous = self._entries.get(viewer_id)
            if previous is not None:
                last, next_at, attempt = previous
                if now < next_at:
                    raise RecoveryBusy(max(1, int((next_at - now) * 1000 + .999)))
            else:
                if len(self._entries) >= self._max_viewers:
                    raise RecoveryBusy(15000)
                attempt = 0
            attempt = min(attempt + 1, 5)
            delay = min(15000, 1000 * 2**(attempt - 1))
            self._entries[viewer_id] = (now, now + delay / 1000, attempt)
            self._active.add(viewer_id)
            return RecoveryPermit(attempt, delay)

    def finish(self, viewer_id, permit):
        with self._lock:
            now = self._clock()
            self._entries[viewer_id] = (now, now + permit.retry_after_ms / 1000, permit.attempt)
            self._active.discard(viewer_id)


def recovery_delivery(reason, delivery, attempt):
    """Buffering favors lazy HLS; repeat decoder/media errors try the other mode."""
    if reason == "buffering":
        return "progressive" if delivery == "hls" and attempt >= 2 else "hls"
    if reason == "media_error" and attempt >= 2:
        return "progressive" if delivery == "hls" else "hls"
    return delivery


class ScheduleBuildRequests:
    """One lazily started worker per backend; no periodic maintenance lease."""

    def __init__(self, factory=LiveScheduleAgent, clock=time.monotonic):
        self._factory = factory
        self._clock = clock
        self._lock = threading.Lock()
        self._last_request = {}
        self._agent = None
        self._closed = False

    def request_build(self, network_name):
        """Return whether a build request was queued, not whether it completed."""
        with self._lock:
            if self._closed:
                return False
            now = self._clock()
            self._last_request = {name: sent for name, sent in self._last_request.items()
                                  if now - sent < REQUEST_INTERVAL}
            if network_name in self._last_request:
                return False
            # Throttle even a failed submission; a later lookup may retry.
            self._last_request[network_name] = now
            try:
                if self._agent is not None and not self._agent.is_alive():
                    self._agent.stop()
                    self._agent = None
                if self._agent is None:
                    self._agent = self._factory(request_only=True)
                return self._agent.request_build(network_name)
            except (OSError, RuntimeError, ValueError):
                logging.getLogger("LiveTV").warning("Schedule build request unavailable; will retry.")
                return False

    def close(self):
        with self._lock:
            self._closed = True
            if self._agent is not None:
                self._agent.stop()
                self._agent = None

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()
