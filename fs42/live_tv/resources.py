"""Process-wide Live TV delivery budgets; no session or schedule mutations."""

import asyncio
import threading
import time


class ResourceLimit(Exception):
    def __init__(self, code, retry_after_ms=1000):
        super().__init__(code)
        self.code = code
        self.retry_after_ms = retry_after_ms


class TranscodeBudget:
    """Nonblocking permits for distinct A/V renders, with separate remux capacity."""

    def __init__(self, maximum):
        if type(maximum) is not int or maximum < 0:
            raise ValueError("Invalid transcode limit")
        self.maximum = maximum
        self._active = 0
        self._remux = 0
        self._lock = threading.Lock()

    def acquire(self, mode):
        with self._lock:
            if mode == "remux":
                if self._remux >= 1:
                    raise ResourceLimit("TRANSCODE_LIMIT")
                self._remux += 1
            else:
                if self._active >= self.maximum:
                    raise ResourceLimit("TRANSCODE_LIMIT")
                self._active += 1

    def release(self, mode):
        with self._lock:
            if mode == "remux":
                self._remux -= 1
            else:
                self._active -= 1


class BandwidthBudget:
    """Atomic aggregate + viewer token buckets for actual response-body bytes.

    All requests for a viewer share a bucket, regardless of channel or URL.
    A bounded burst (at most one second or one chunk) permits normal range and
    segment delivery without allowing parallel requests to multiply the rate.
    """

    def __init__(self, viewer_kbps, total_kbps, max_viewers, chunk_bytes,
                 *, monotonic=time.monotonic):
        if any(type(n) is not int or n < 1 for n in
               (viewer_kbps, total_kbps, max_viewers, chunk_bytes)):
            raise ValueError("Invalid bandwidth limit")
        self.viewer_rate = viewer_kbps * 125
        self.total_rate = total_kbps * 125
        self.viewer_capacity = min(chunk_bytes, self.viewer_rate)
        self.total_capacity = min(chunk_bytes, self.total_rate)
        self.chunk_bytes = min(self.viewer_capacity, self.total_capacity)
        self._max_entries = max(64, max_viewers * 2)
        self._clock = monotonic
        now = monotonic()
        self._total = (self.total_capacity, now)
        self._viewers = {}
        self._lock = threading.Lock()

    @staticmethod
    def _refill(bucket, now, rate, capacity):
        available, last = bucket
        elapsed = max(0, now - last)
        if elapsed >= 1:
            return capacity
        return min(capacity, available + elapsed * rate)

    def try_consume(self, viewer_id, size):
        """Debit both buckets or neither; return seconds until another attempt."""
        if type(size) is not int or not 0 < size <= self.chunk_bytes:
            raise ValueError("Invalid bandwidth debit")
        with self._lock:
            now = self._clock()
            # After a full second the bounded bucket is full again; removing
            # idle records cannot grant extra traffic or reset an active debt.
            self._viewers = {key: bucket for key, bucket in self._viewers.items()
                             if now - bucket[1] < 1}
            viewer = self._viewers.get(viewer_id)
            if viewer is None and len(self._viewers) >= self._max_entries:
                return max(.001, min(1 - (now - b[1]) for b in self._viewers.values()))
            viewer = viewer or (self.viewer_capacity, now)
            per = self._refill(viewer, now, self.viewer_rate, self.viewer_capacity)
            total = self._refill(self._total, now, self.total_rate, self.total_capacity)
            delay = max(0, (size - per) / self.viewer_rate, (size - total) / self.total_rate)
            if delay > 0:
                return delay
            self._viewers[viewer_id] = (per - size, now)
            self._total = (total - size, now)
            return 0

    async def consume(self, viewer_id, size, timeout):
        deadline = self._clock() + timeout
        while True:
            delay = self.try_consume(viewer_id, size)
            if delay == 0:
                return
            if self._clock() + delay > deadline:
                raise ResourceLimit("BANDWIDTH_LIMIT", max(1000, int(delay * 1000 + 1)))
            await asyncio.sleep(max(.001, delay))
