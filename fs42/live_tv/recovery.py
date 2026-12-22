"""Bounded, request-only access to the existing shared schedule worker."""

import logging
import threading
import time

from fs42.live_schedule_agent import LiveScheduleAgent

# Poll the schedule as often as needed, but don't flood the worker queue.
# The worker separately enforces its original ten-minute build cooldown.
REQUEST_INTERVAL = 5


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
