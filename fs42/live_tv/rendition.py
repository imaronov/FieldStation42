"""Select and produce bounded progressive MP4 with private viewer bindings."""

from collections import OrderedDict
from concurrent.futures import Future, TimeoutError
from dataclasses import dataclass, field
import os
import subprocess
import threading
import time

from .probe import _FORMATS, _MAX_STREAMS, _IMAGE_FORMATS, TEXT_SUBTITLE_CODECS, file_identity
from .quality import QualityProfile, resolve_quality


MAX_OUTPUT_BYTES = 64 * 1024 * 1024
MAX_RETAINED_BYTES = 128 * 1024 * 1024
RENDER_TIMEOUT = 45
PROFILE = "progressive-mp4-v1"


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
    quality: QualityProfile = QualityProfile()
    subtitle_index: int | None = None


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
    quality: str = "1080p"
    audio_only: bool = False
    audio_track: int | None = None
    subtitle_track: int | None = None
    subtitle_url: str | None = None


def _primary(streams, kind):
    return min((s for s in streams if s.kind == kind and not s.attached_picture),
               key=lambda s: (not s.default, s.index), default=None)


def _track(streams, kind, index):
    if type(index) is not int or index < 0:
        raise RenditionError("track_unavailable")
    for stream in streams:
        if (stream.index == index and stream.kind == kind and not stream.attached_picture
                and (stream.codec in TEXT_SUBTITLE_CODECS if kind == "subtitle" else bool(stream.codec))):
            return stream
    raise RenditionError("track_unavailable")


def _video_ok(stream, profile):
    return stream is None or (stream.codec == "h264" and stream.pixel_format == "yuv420p"
                              and stream.profile in {"Baseline", "Constrained Baseline", "Main", "High"}
                              and profile.permits(stream.width, stream.height))


def _audio_ok(stream):
    return stream is None or (stream.codec == "aac" and stream.profile == "LC"
                              and stream.channels in (1, 2)
                              and stream.sample_rate in (44100, 48000))


def choose_delivery(metadata, suffix, mime, start, end, seek, *,
                    quality="auto", max_resolution="1080p", viewer_max="original",
                    max_bitrate_kbps=8000, audio_only=False, audio_track=None, subtitle_track=None):
    """Plan interval is authoritative; stream-copy only for a known whole file."""
    if not 0 <= start <= seek < end:
        raise RenditionError("invalid_interval")
    video, audio = _primary(metadata.streams, "video"), _primary(metadata.streams, "audio")
    if audio_track is not None:
        audio = _track(metadata.streams, "audio", audio_track)
    subtitle = _track(metadata.streams, "subtitle", subtitle_track) if subtitle_track is not None else None
    index_s = subtitle.index if subtitle else None
    aliases = set(metadata.containers)
    if audio_only:
        if audio is None:
            raise RenditionError("no_compatible_audio")
        video = None
    try:
        profile = resolve_quality(quality, max_resolution, viewer_max,
                                  video.width if video else None, video.height if video else None,
                                  max_bitrate_kbps, video is not None, audio is not None)
    except ValueError:
        raise RenditionError("invalid_quality") from None
    if video is None and audio is None:
        raise RenditionError("no_playable_stream")
    # Still slates have no media duration; do not send animated GIF/WebP as a
    # static asset. Raw authorized source delivery remains available separately.
    image_formats = {".png": ("png_pipe", "png"), ".jpg": ("jpeg_pipe", "mjpeg"),
                     ".jpeg": ("jpeg_pipe", "mjpeg")}
    if (suffix in image_formats and video and audio is None
            and len(metadata.streams) == 1 and metadata.duration_ms is None
            and image_formats[suffix][0] in aliases and video.codec == image_formats[suffix][1]):
        return DeliveryChoice("direct", mime, video.index, None, start, end, profile, index_s)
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
    compatible = _video_ok(video, profile) and _audio_ok(audio)
    # Direct play only when the verified container and extension agree and
    # no other tracks (including cover art/data) would be delivered.
    if whole and len(metadata.streams) == play_count:
        if compatible and "mp4" in aliases and suffix in {".mp4", ".m4v", ".m4a"}:
            if (video and suffix != ".m4a") or (not video and suffix == ".m4a"):
                return DeliveryChoice("direct", mime, index_v, index_a, start, end, profile, index_s)
        if (audio and not video and suffix == ".mp3" and "mp3" in aliases and audio.codec == "mp3"
                and audio.channels in (1, 2) and audio.sample_rate in (32000, 44100, 48000)):
            return DeliveryChoice("direct", mime, None, index_a, start, end, profile, index_s)
    mode = "remux" if whole and compatible else "transcode"
    return DeliveryChoice(mode, "video/mp4" if video else "audio/mp4", index_v, index_a, start, end, profile, index_s)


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
        profile = choice.quality
        if choice.video_index is not None:
            if profile.video_kbps < 64:
                raise RenditionError("video_budget_too_low")
            scale = ("scale=w='max(2,trunc(iw/2)*2)':h='max(2,trunc(ih/2)*2)'"
                     if profile.width is None else
                     f"scale=w='min({profile.width},iw)':h='min({profile.height},ih)':"
                     "force_original_aspect_ratio=decrease:force_divisible_by=2")
            command += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
                        "-vf", scale, "-pix_fmt", "yuv420p",
                        "-maxrate", f"{profile.video_kbps}k", "-bufsize", f"{profile.video_kbps*2}k",
                        "-threads:v", "2", "-filter_threads", "1"]
        if choice.audio_index is not None:
            if profile.audio_kbps < 32:
                raise RenditionError("audio_budget_too_low")
            command += ["-c:a", "aac", "-profile:a", "aac_low", "-ac", "2",
                        "-ar", "48000", "-b:a", f"{profile.audio_kbps}k"]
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


def rendition_key(path, identity, choice):
    """Only byte-affecting inputs; no viewer ID, revision, timing or subtitle URL."""
    return (str(path), identity, PROFILE, choice.mode, choice.mime,
            choice.source_start_ms, choice.source_end_ms, choice.video_index, choice.audio_index,
            choice.quality.cache_key(choice.video_index, choice.audio_index))


class RenditionStore:
    """Shared immutable bytes; private, expiring viewer URL bindings.

    An artifact is counted once even when many viewers reference it. Eviction
    invalidates its bindings rather than replacing bytes behind an old URL.
    Callers must check their own authorization on every access.
    """

    def __init__(self, max_bytes=MAX_RETAINED_BYTES, max_entries=16, runner=None, budget=None):
        if max_bytes < 1 or max_entries < 1:
            raise ValueError("Invalid rendition store limits")
        self._max_bytes = max_bytes
        self._max_entries = max_entries
        self._lock = threading.Lock()
        self._items = OrderedDict()
        self._artifacts = OrderedDict()
        self._keys = {}
        self._inflight = {}
        self._budget = budget
        self._bytes = 0
        self.runner = runner or render

    def produce(self, path, handle, choice, check):
        check()
        identity = file_identity(os.fstat(handle.fileno()))
        key = rendition_key(path, identity, choice)
        with self._lock:
            artifact = self._keys.get(key)
            cached = self._artifacts.get(artifact)
            if cached is not None:
                self._artifacts.move_to_end(artifact)
            else:
                future = self._inflight.get(key)
                owner = future is None
                if owner:
                    # Preserve the existing one-render concurrency budget.
                    if self._budget is not None:
                        self._budget.acquire(choice.mode)
                    elif self._inflight:
                        raise RenditionError("render_busy")
                    future = self._inflight[key] = Future()
        if cached is not None:
            check()
            return cached[1]
        if not owner:
            deadline = time.monotonic() + RENDER_TIMEOUT + 2
            while True:
                check()
                if time.monotonic() >= deadline:
                    raise RenditionError("render_busy")
                try:
                    result = future.result(timeout=.2)
                    break
                except TimeoutError:
                    continue
            check()
            if result is None:
                # Do not disclose the producing viewer's failure or auth state.
                raise RenditionError("render_retry")
            return result
        result = None
        try:
            check()
            data = self.runner(path, handle, choice, check)
            check()
            if (not isinstance(data, bytes) or not 0 < len(data) <= min(MAX_OUTPUT_BYTES, self._max_bytes)
                    or not _valid_mp4(data)):
                raise RenditionError("invalid_output")
            if file_identity(os.fstat(handle.fileno())) != identity:
                raise RenditionError("source_changed")
            result = data
            return result
        finally:
            with self._lock:
                if result is not None:
                    self._remember(result, key)
                del self._inflight[key]
                future.set_result(result)
                if self._budget is not None:
                    self._budget.release(choice.mode)

    def _remember(self, data, cache_key=None):
        """Under the store lock, retain one immutable byte object and its key."""
        artifact = id(data)
        if artifact not in self._artifacts:
            self._artifacts[artifact] = (cache_key, data)
            self._bytes += len(data)
        elif cache_key is not None:
            old_key, _ = self._artifacts[artifact]
            if old_key is not None and old_key != cache_key and self._keys.get(old_key) == artifact:
                del self._keys[old_key]
            self._artifacts[artifact] = (cache_key, data)
        if cache_key is not None:
            self._keys[cache_key] = artifact
        self._artifacts.move_to_end(artifact)
        while self._bytes > self._max_bytes or len(self._artifacts) > self._max_entries:
            removed_id, (removed_key, removed) = self._artifacts.popitem(last=False)
            self._bytes -= len(removed)
            if removed_key is not None and self._keys.get(removed_key) == removed_id:
                del self._keys[removed_key]
            for binding, item in list(self._items.items()):
                if item.data is removed:
                    del self._items[binding]

    def _prune(self, now):
        for key, item in list(self._items.items()):
            if item.ref.valid_until_ms <= now:
                del self._items[key]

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
            self._remember(item.data)
            self._items[key] = item
            while len(self._items) > self._max_entries:
                self._items.popitem(last=False)

    def get(self, viewer_id, media_id, now):
        with self._lock:
            self._prune(now)
            key = (viewer_id, media_id)
            item = self._items.get(key)
            if item is not None:
                self._items.move_to_end(key)
                self._artifacts.move_to_end(id(item.data))
            return item
