"""Private entry-scoped HLS playlists and shared immutable segment bytes."""

from collections import OrderedDict
from concurrent.futures import Future, TimeoutError
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import threading
import time

from .rendition import DeliveryChoice, RenditionError, ffmpeg_command, _run
from .quality import QualityProfile

SEGMENT_MS = 6000
MAX_SEGMENTS = 2048
MAX_SEGMENT_BYTES = 8 * 1024 * 1024
MAX_CACHE_BYTES = 128 * 1024 * 1024
PROFILE = "h264-aac-ts-v2"
SEGMENT_TIMEOUT = 30


@dataclass(frozen=True)
class HLSReference:
    media_id: str
    media_url: str
    valid_until_ms: int
    source_start_ms: int
    source_end_ms: int
    anchor_server_ms: int
    seek_ms: int
    mode: str = "hls"
    quality: str = "1080p"
    audio_only: bool = False
    audio_track: int | None = None
    subtitle_track: int | None = None
    subtitle_url: str | None = None


@dataclass(frozen=True)
class Segment:
    segment_id: str
    start_ms: int
    end_ms: int


@dataclass(frozen=True)
class HLSPlan:
    source_id: str
    ref: HLSReference
    video_index: int | None
    audio_index: int | None
    segments: tuple[Segment, ...]
    quality: QualityProfile = QualityProfile()

    def segment(self, segment_id):
        return next((s for s in self.segments if s.segment_id == segment_id), None)

    def playlist(self):
        # Each independently encoded TS restarts its timestamp sequence.
        # A discontinuity explicitly separates those timestamp domains.
        target = max((s.end_ms - s.start_ms + 999) // 1000 for s in self.segments)
        lines = ["#EXTM3U", "#EXT-X-VERSION:3", f"#EXT-X-TARGETDURATION:{target}",
                 "#EXT-X-MEDIA-SEQUENCE:0", "#EXT-X-PLAYLIST-TYPE:VOD",
                 "#EXT-X-INDEPENDENT-SEGMENTS"]
        for i, segment in enumerate(self.segments):
            if i:
                lines.append("#EXT-X-DISCONTINUITY")
            epoch = self.ref.anchor_server_ms + segment.start_ms - self.ref.source_start_ms
            stamp = datetime.fromtimestamp(epoch / 1000, timezone.utc).isoformat(timespec="milliseconds")
            lines.append("#EXT-X-PROGRAM-DATE-TIME:" + stamp.replace("+00:00", "Z"))
            duration = segment.end_ms - segment.start_ms
            lines.extend((f"#EXTINF:{duration // 1000}.{duration % 1000:03d},",
                          "segments/" + segment.segment_id))
        return ("\n".join(lines + ["#EXT-X-ENDLIST"]) + "\n").encode("ascii")


def make_plan(source_id, ref, video, audio, digest, quality=QualityProfile()):
    count = (ref.source_end_ms - ref.source_start_ms + SEGMENT_MS - 1) // SEGMENT_MS
    if not 1 <= count <= MAX_SEGMENTS or (video is None and audio is None):
        raise RenditionError("invalid_hls_window")
    segments = tuple(Segment(digest(["hls-segment", ref.media_id, index]), start,
                             min(start + SEGMENT_MS, ref.source_end_ms))
                     for index, start in enumerate(range(ref.source_start_ms, ref.source_end_ms, SEGMENT_MS)))
    return HLSPlan(source_id, ref, video, audio, segments, quality)


def segment_key(path, identity, plan, segment):
    # No viewer/token/schedule ID in the bytes cache: only immutable source,
    # exact interval, selected tracks and fixed encoding profile.
    return (str(path), identity, segment.start_ms, segment.end_ms,
            plan.video_index, plan.audio_index, PROFILE,
            plan.quality.cache_key(plan.video_index, plan.audio_index))


def segment_command(path, handle, plan, segment):
    choice = DeliveryChoice("transcode", "video/mp2t", plan.video_index, plan.audio_index,
                            segment.start_ms, segment.end_ms, plan.quality)
    command, fds = ffmpeg_command(path, handle, choice)
    # Reuse the existing local-only input, accurate clip, default stream maps
    # and fixed H.264/AAC encoding. Replace only the progressive MP4 muxer.
    command = command[:command.index("-movflags")] + [
        "-mpegts_flags", "+resend_headers", "-muxdelay", "0", "-muxpreload", "0",
        "-f", "mpegts", "pipe:1"]
    return command, fds


def valid_ts(data):
    # Basic transport framing check, not a decoder or browser compatibility test.
    return (isinstance(data, bytes) and len(data) >= 188 * 3
            and len(data) % 188 == 0
            and all(data[i] == 0x47 for i in range(0, len(data), 188)))


def render_segment(path, handle, plan, segment, check):
    command, fds = segment_command(path, handle, plan, segment)
    data = _run(command, fds, check, max_bytes=MAX_SEGMENT_BYTES, timeout=SEGMENT_TIMEOUT)
    if not valid_ts(data):
        raise RenditionError("invalid_segment")
    return data


@dataclass(frozen=True)
class SegmentBytes:
    data: bytes
    etag: bytes


class HLSStore:
    """Bounded plans and shared bytes; callers must authorize before access."""

    def __init__(self, max_plans=64, max_segments=512, max_bytes=MAX_CACHE_BYTES,
                 max_inflight=2, runner=None, budget=None):
        if min(max_plans, max_segments, max_bytes, max_inflight) < 1:
            raise ValueError("Invalid HLS cache limits")
        self._max_plans, self._max_segments, self._max_bytes = max_plans, max_segments, max_bytes
        self._max_inflight = max_inflight
        self._budget = budget
        self._plans, self._cache, self._inflight = OrderedDict(), OrderedDict(), {}
        self._bytes = 0
        self._lock = threading.Lock()
        self.runner = runner or render_segment

    def _prune(self, now):
        for key, plan in list(self._plans.items()):
            if plan.ref.valid_until_ms <= now:
                del self._plans[key]

    def put_plan(self, viewer_id, plan, now):
        with self._lock:
            self._prune(now)
            if plan.ref.valid_until_ms <= now:
                raise RenditionError("expired")
            key = (viewer_id, plan.ref.media_id)
            self._plans[key] = plan
            self._plans.move_to_end(key)
            while len(self._plans) > self._max_plans:
                self._plans.popitem(last=False)

    def plan(self, viewer_id, media_id, now):
        with self._lock:
            self._prune(now)
            key = (viewer_id, media_id)
            plan = self._plans.get(key)
            if plan is not None:
                self._plans.move_to_end(key)
            return plan

    def get_segment(self, path, identity, handle, plan, segment, check):
        check()
        key = segment_key(path, identity, plan, segment)
        with self._lock:
            cached = self._cache.get(key)
            if cached is not None:
                self._cache.move_to_end(key)
            else:
                future = self._inflight.get(key)
                owner = future is None
                if owner:
                    if self._budget is not None:
                        self._budget.acquire("transcode")
                    elif len(self._inflight) >= self._max_inflight:
                        raise RenditionError("segment_busy")
                    future = self._inflight[key] = Future()
        if cached is not None:
            check()
            return cached
        if not owner:
            deadline = time.monotonic() + SEGMENT_TIMEOUT + 2
            while True:
                check()
                if time.monotonic() >= deadline:
                    raise RenditionError("segment_busy")
                try:
                    result = future.result(timeout=.2)
                    break
                except TimeoutError:
                    continue
            check()
            if result is None:
                raise RenditionError("segment_retry")
            return result
        result = None
        try:
            data = self.runner(path, handle, plan, segment, check)
            check()
            if len(data) > MAX_SEGMENT_BYTES or not valid_ts(data):
                raise RenditionError("invalid_segment")
            result = SegmentBytes(data, ('"' + hashlib.sha256(data).hexdigest() + '"').encode("ascii"))
            return result
        finally:
            with self._lock:
                if result is not None and len(result.data) <= self._max_bytes:
                    self._cache[key] = result
                    self._bytes += len(result.data)
                    while len(self._cache) > self._max_segments or self._bytes > self._max_bytes:
                        _, removed = self._cache.popitem(last=False)
                        self._bytes -= len(removed.data)
                del self._inflight[key]
                # Never pass another viewer's auth exception to a waiter.
                future.set_result(result)
                if self._budget is not None:
                    self._budget.release("transcode")
