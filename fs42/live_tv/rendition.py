"""Select and produce a bounded private progressive MP4 rendition.

This is not an HLS segmenter, shared transcode cache, or viewer registry.
"""

from collections import OrderedDict
from dataclasses import dataclass, field
import os
import subprocess
import threading
import time

from .probe import _FORMATS, _MAX_STREAMS, _IMAGE_FORMATS


MAX_OUTPUT_BYTES = 64 * 1024 * 1024
MAX_RETAINED_BYTES = 128 * 1024 * 1024
RENDER_TIMEOUT = 45


class RenditionError(Exception):
    """Fixed failure reason; never expose command lines or subprocess output."""


@dataclass(frozen=True)
class DeliveryChoice:
    mode: str
    mime: str
    video_index: int | None
    audio_index: int | None
    source_start_ms: int
    source_end_ms: int


@dataclass(frozen=True)
class DeliveryReference:
    media_id: str
    media_url: str
    valid_until_ms: int
    mode: str
    mime: str
    source_start_ms: int
    source_end_ms: int
    anchor_server_ms: int
    seek_ms: int


def _primary(streams, kind):
    return min((s for s in streams if s.kind == kind and not s.attached_picture),
               key=lambda s: (not s.default, s.index), default=None)


def _video_ok(stream):
    return stream is None or (stream.codec == "h264" and stream.pixel_format == "yuv420p"
                              and stream.profile in {"Baseline", "Constrained Baseline", "Main", "High"}
                              and stream.width is not None and 0 < stream.width <= 1920
                              and stream.height is not None and 0 < stream.height <= 1080)


def _audio_ok(stream):
    return stream is None or (stream.codec == "aac" and stream.profile == "LC"
                              and stream.channels in (1, 2)
                              and stream.sample_rate in (44100, 48000))


def choose_delivery(metadata, suffix, mime, start, end, seek):
    """Plan interval is authoritative; stream-copy only for a known whole file."""
    if not 0 <= start <= seek < end:
        raise RenditionError("invalid_interval")
    video, audio = _primary(metadata.streams, "video"), _primary(metadata.streams, "audio")
    aliases = set(metadata.containers)
    if video is None and audio is None:
        raise RenditionError("no_playable_stream")
    # Still slates have no media duration; do not send animated GIF/WebP as a
    # static asset. Raw authorized source delivery remains available separately.
    image_formats = {".png": ("png_pipe", "png"), ".jpg": ("jpeg_pipe", "mjpeg"),
                     ".jpeg": ("jpeg_pipe", "mjpeg")}
    if (suffix in image_formats and video and audio is None
            and len(metadata.streams) == 1 and metadata.duration_ms is None
            and image_formats[suffix][0] in aliases and video.codec == image_formats[suffix][1]):
        return DeliveryChoice("direct", mime, video.index, None, start, end)
    if suffix in _IMAGE_FORMATS:
        raise RenditionError("unsupported_image")
    duration = metadata.duration_ms
    if duration is not None and seek >= duration:
        raise RenditionError("source_ended")
    whole = (start == 0 and metadata.duration_source == "container"
             and duration is not None and 0 < duration <= end)
    end = min(end, duration) if duration is not None else end
    index_v = video.index if video else None
    index_a = audio.index if audio else None
    play_count = int(video is not None) + int(audio is not None)
    compatible = _video_ok(video) and _audio_ok(audio)
    # Direct play only when the verified container and extension agree and
    # no other tracks (including cover art/data) would be delivered.
    if whole and len(metadata.streams) == play_count:
        if compatible and "mp4" in aliases and suffix in {".mp4", ".m4v", ".m4a"}:
            if (video and suffix != ".m4a") or (not video and suffix == ".m4a"):
                return DeliveryChoice("direct", mime, index_v, index_a, start, end)
        if audio and not video and suffix == ".mp3" and "mp3" in aliases and audio.codec == "mp3":
            return DeliveryChoice("direct", mime, None, index_a, start, end)
    mode = "remux" if whole and compatible else "transcode"
    return DeliveryChoice(mode, "video/mp4" if video else "audio/mp4", index_v, index_a, start, end)


def _seconds(ms):
    return f"{ms // 1000}.{ms % 1000:03d}"


def ffmpeg_command(path, handle, choice):
    """Fixed local-file input and output; never accept client command options."""
    if choice.mode not in ("remux", "transcode"):
        raise RenditionError("invalid_mode")
    fd = handle.fileno()
    use_fd = os.name == "posix" and os.path.isdir("/proc/self/fd")
    source = f"/proc/self/fd/{fd}" if use_fd else str(path)
    command = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-xerror",
               "-protocol_whitelist", "file", "-format_whitelist", _FORMATS,
               "-max_streams", str(_MAX_STREAMS), "-probesize", "5000000",
               "-analyzeduration", "5000000", "-threads", "2"]
    if choice.mode == "transcode" and choice.source_start_ms:
        command += ["-ss", _seconds(choice.source_start_ms), "-accurate_seek"]
    command += ["-i", source]
    for index in (choice.video_index, choice.audio_index):
        if index is not None:
            command += ["-map", f"0:{index}"]
    command += ["-map_metadata", "-1", "-map_metadata:s", "-1", "-map_chapters", "-1", "-sn", "-dn"]
    if choice.mode == "remux":
        # Never stream-copy a clip; keyframe seek is not frame-accurate.
        if choice.source_start_ms != 0:
            raise RenditionError("invalid_interval")
        command += ["-c", "copy"]
    else:
        command += ["-t", _seconds(choice.source_end_ms - choice.source_start_ms)]
        if choice.video_index is not None:
            command += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
                        "-vf", "scale=w='min(1920,iw)':h='min(1080,ih)':force_original_aspect_ratio=decrease:force_divisible_by=2",
                        "-pix_fmt", "yuv420p", "-maxrate", "4M", "-bufsize", "8M",
                        "-threads:v", "2", "-filter_threads", "1"]
        if choice.audio_index is not None:
            command += ["-c:a", "aac", "-profile:a", "aac_low", "-ac", "2",
                        "-ar", "48000", "-b:a", "128k"]
    command += ["-movflags", "+frag_keyframe+empty_moov+default_base_moof",
                "-frag_duration", "2000000", "-f", "mp4", "pipe:1"]
    return command, (fd,) if use_fd else ()


def _valid_mp4(data):
    """Reject empty/truncated output and successful commands without media."""
    position, boxes, has_payload = 0, set(), False
    while position + 8 <= len(data):
        length = int.from_bytes(data[position:position+4], "big")
        kind = data[position+4:position+8]
        header = 8
        if length == 1:
            if position + 16 > len(data):
                return False
            length = int.from_bytes(data[position+8:position+16], "big")
            header = 16
        elif length == 0:
            length = len(data) - position
        if length < header or position + length > len(data):
            return False
        boxes.add(kind)
        has_payload |= kind == b"mdat" and length > header
        position += length
    return position == len(data) and {b"ftyp", b"moov", b"moof", b"mdat"} <= boxes and has_payload


def _run(command, pass_fds, check, *, max_bytes=MAX_OUTPUT_BYTES, timeout=RENDER_TIMEOUT):
    """Capture a bounded MP4; terminate and reap on expiry, revocation or error."""
    options = {"pass_fds": pass_fds} if pass_fds else {}
    try:
        with subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, **options) as child:
            result = []
            def read():
                try:
                    data = child.stdout.read(max_bytes + 1)
                    result.append(data)
                    if len(data) > max_bytes:
                        child.kill()
                except OSError:
                    pass
            reader = threading.Thread(target=read, daemon=True)
            reader.start()
            deadline = time.monotonic() + timeout
            try:
                while child.poll() is None:
                    check()
                    if time.monotonic() >= deadline:
                        raise RenditionError("render_timeout")
                    try:
                        child.wait(timeout=.2)
                    except subprocess.TimeoutExpired:
                        pass
            finally:
                if child.poll() is None:
                    child.kill()
                child.wait()
                reader.join()
            check()
            if child.returncode != 0 or not result or len(result[0]) > max_bytes:
                raise RenditionError("render_failed")
            return result[0]
    except OSError:
        raise RenditionError("render_unavailable") from None


def render(path, handle, choice, check):
    command, fds = ffmpeg_command(path, handle, choice)
    data = _run(command, fds, check)
    if not _valid_mp4(data):
        raise RenditionError("invalid_output")
    return data


@dataclass(frozen=True)
class PreparedRendition:
    source_id: str
    ref: DeliveryReference
    data: bytes = field(repr=False)


class RenditionStore:
    """Small per-viewer prepared-representation store, not a shared cache."""

    def __init__(self, max_bytes=MAX_RETAINED_BYTES, max_entries=16, runner=None):
        if max_bytes < 1 or max_entries < 1:
            raise ValueError("Invalid rendition store limits")
        self._max_bytes = max_bytes
        self._max_entries = max_entries
        self._lock = threading.Lock()
        self._items = OrderedDict()
        self._bytes = 0
        self._slot = threading.BoundedSemaphore(1)
        self.runner = runner or render

    def produce(self, path, handle, choice, check):
        if not self._slot.acquire(blocking=False):
            raise RenditionError("render_busy")
        try:
            check()
            data = self.runner(path, handle, choice, check)
            check()
            if (not isinstance(data, bytes) or not 0 < len(data) <= min(MAX_OUTPUT_BYTES, self._max_bytes)
                    or not _valid_mp4(data)):
                raise RenditionError("invalid_output")
            return data
        finally:
            self._slot.release()

    def _prune(self, now):
        for key, item in list(self._items.items()):
            if item.ref.valid_until_ms <= now:
                self._bytes -= len(self._items.pop(key).data)

    def put(self, viewer_id, item, now):
        with self._lock:
            self._prune(now)
            if item.ref.valid_until_ms <= now:
                raise RenditionError("expired")
            if len(item.data) > self._max_bytes:
                raise RenditionError("render_too_large")
            key = (viewer_id, item.ref.media_id)
            if key in self._items:
                raise RenditionError("duplicate_rendition")
            self._items[key] = item
            self._bytes += len(item.data)
            while self._bytes > self._max_bytes or len(self._items) > self._max_entries:
                _, removed = self._items.popitem(last=False)
                self._bytes -= len(removed.data)

    def get(self, viewer_id, media_id, now):
        with self._lock:
            self._prune(now)
            key = (viewer_id, media_id)
            item = self._items.get(key)
            if item is not None:
                self._items.move_to_end(key)
            return item
