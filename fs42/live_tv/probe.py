"""Bounded, process-local FFprobe metadata for an already authorized media file."""

from collections import OrderedDict
from concurrent.futures import Future, TimeoutError
from dataclasses import dataclass
import json
import math
import os
import re
import stat
import subprocess
import threading
import time

_MAX_STREAMS = 64
_MAX_OUTPUT = 256 * 1024
_TIMEOUT = 15
_FORMATS = ("mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,avi,mpeg,mpegts,"
            "mp3,aac,ogg,wav,flac,png_pipe,jpeg_pipe,gif,webp_pipe")
_IMAGE_FORMATS = {".png": "png_pipe", ".jpg": "jpeg_pipe", ".jpeg": "jpeg_pipe",
                  ".gif": "gif", ".webp": "webp_pipe"}
_NAME = re.compile(r"[A-Za-z0-9_.-]{1,80}\Z")


class ProbeError(Exception):
    """Stable internal reason; never includes source names or subprocess output."""


def file_identity(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


@dataclass(frozen=True)
class StreamMetadata:
    index: int
    kind: str
    codec: str | None
    profile: str | None
    pixel_format: str | None
    width: int | None
    height: int | None
    channels: int | None
    sample_rate: int | None
    duration_ms: int | None
    default: bool
    attached_picture: bool
    language: str | None = None
    forced: bool = False


@dataclass(frozen=True)
class MediaMetadata:
    containers: tuple[str, ...]
    streams: tuple[StreamMetadata, ...]
    duration_ms: int | None
    duration_source: str | None


def _integer(value):
    if type(value) not in (str, int):
        return None
    try:
        result = int(value)
    except ValueError:
        return None
    return result if 0 <= result <= 2**31 - 1 else None


def _milliseconds(value):
    if type(value) not in (str, int, float):
        return None
    try:
        seconds = float(value)
    except (ValueError, OverflowError):
        return None
    if not math.isfinite(seconds) or not 0 <= seconds <= 2**53 / 1000:
        return None
    return round(seconds * 1000)


def _name(value):
    return value if isinstance(value, str) and _NAME.fullmatch(value) else None


def _profile(value):
    return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_. +()-]{1,80}", value) else None


TEXT_SUBTITLE_CODECS = frozenset({"subrip", "ass", "ssa", "mov_text", "webvtt", "text"})

@dataclass(frozen=True)
class TrackOption:
    index: int
    kind: str
    codec: str | None
    language: str | None
    default: bool
    forced: bool
    selectable: bool


def available_tracks(metadata):
    return tuple(TrackOption(s.index, s.kind, s.codec, s.language, s.default, s.forced,
                             bool(s.codec) if s.kind == "audio" else s.codec in TEXT_SUBTITLE_CODECS)
                 for s in metadata.streams if s.kind in ("audio", "subtitle"))


def _language(value):
    return (value.lower() if isinstance(value, str) and
            re.fullmatch(r"[A-Za-z]{2,8}(?:-[A-Za-z0-9]{1,8}){0,3}", value) else None)


def parse_metadata(raw):
    """Keep only trusted-shape stream fields and sanitized language tags."""
    try:
        if len(raw) > _MAX_OUTPUT:
            raise ValueError
        doc = json.loads(raw)
        fmt, rows = doc["format"], doc["streams"]
        if not isinstance(fmt, dict) or not isinstance(rows, list) or not 1 <= len(rows) <= _MAX_STREAMS:
            raise ValueError
        containers = tuple(dict.fromkeys(fmt["format_name"].split(",")))
        if not containers or any(not _name(name) for name in containers):
            raise ValueError
        streams = []
        indices = set()
        for row in rows:
            index = _integer(row["index"])
            if index is None or index in indices:
                raise ValueError
            indices.add(index)
            kind = _name(row.get("codec_type")) or "unknown"
            disposition = row.get("disposition", {})
            streams.append(StreamMetadata(
                index, kind, _name(row.get("codec_name")), _profile(row.get("profile")),
                _name(row.get("pix_fmt")), _integer(row.get("width")), _integer(row.get("height")),
                _integer(row.get("channels")), _integer(row.get("sample_rate")),
                _milliseconds(row.get("duration")), disposition.get("default") == 1,
                disposition.get("attached_pic") == 1,
                _language(row.get("tags", {}).get("language")), disposition.get("forced") == 1,
            ))
        duration = _milliseconds(fmt.get("duration"))
        source = "container" if duration is not None else None
        if duration is None:
            durations = [s.duration_ms for s in streams if s.kind in ("video", "audio")
                         and not s.attached_picture and s.duration_ms is not None]
            if durations:
                duration, source = max(durations), "stream"
        return MediaMetadata(containers, tuple(streams), duration, source)
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError, OverflowError):
        raise ProbeError("invalid_metadata") from None


def _bounded_output(command, timeout, pass_fds=()):
    """Drain at most MAX_OUTPUT+1 bytes; kill and reap on timeout/overflow."""
    options = {"pass_fds": pass_fds} if pass_fds else {}
    try:
        with subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, **options) as child:
            chunks = []
            def read():
                try:
                    chunks.append(child.stdout.read(_MAX_OUTPUT + 1))
                    if len(chunks[0]) > _MAX_OUTPUT:
                        child.kill()
                except OSError:
                    pass

            reader = threading.Thread(target=read, daemon=True)
            reader.start()
            try:
                child.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
                raise ProbeError("probe_timeout") from None
            finally:
                reader.join()
            if child.returncode != 0 or not chunks or len(chunks[0]) > _MAX_OUTPUT:
                raise ProbeError("probe_failed")
            return chunks[0]
    except OSError:
        raise ProbeError("probe_unavailable") from None


def _ffprobe(path, handle):
    # File-only protocol and elementary/container demuxers (not playlists,
    # concat or image sequences). Linux can probe the verified open descriptor.
    fd = handle.fileno()
    use_fd = os.name == "posix" and os.path.isdir("/proc/self/fd")
    source = f"/proc/self/fd/{fd}" if use_fd else str(path)
    command = ["ffprobe", "-v", "error", "-protocol_whitelist", "file",
               "-format_whitelist", _FORMATS, "-max_streams", str(_MAX_STREAMS),
               "-probesize", "5000000", "-analyzeduration", "5000000"]
    if path.suffix.lower() in _IMAGE_FORMATS:
        command += ["-f", _IMAGE_FORMATS[path.suffix.lower()]]
    command += ["-show_entries",
                "format=format_name,duration:stream=index,codec_type,codec_name,profile,"
                "pix_fmt,width,height,channels,sample_rate,duration:"
                "stream_disposition=default,attached_pic,forced:stream_tags=language", "-of", "json", "-i", source]
    return parse_metadata(_bounded_output(command, _TIMEOUT, (fd,) if use_fd else ()))


def _verify(path, identity, handle):
    try:
        for info in (os.fstat(handle.fileno()), path.stat()):
            if not stat.S_ISREG(info.st_mode) or file_identity(info) != identity:
                raise ProbeError("source_changed")
    except (OSError, ValueError):
        raise ProbeError("source_changed") from None


class MediaProbeCache:
    """LRU of immutable metadata keyed by canonical path and full file identity.

    Same-file requests share one probe; distinct concurrent misses are capped.
    Failed probes have a short retry delay, but stale sources are never cached.
    """

    def __init__(self, max_entries=256, max_inflight=2, failure_ttl=5,
                 runner=None, monotonic=time.monotonic):
        if max_entries < 1 or max_inflight < 1 or failure_ttl < 0:
            raise ValueError("Invalid probe cache limits")
        self._max_entries = max_entries
        self._max_inflight = max_inflight
        self._failure_ttl = failure_ttl
        self._runner = runner or _ffprobe
        self._monotonic = monotonic
        self._lock = threading.Lock()
        self._entries = OrderedDict()
        self._inflight = {}

    def get(self, path, identity, handle):
        _verify(path, identity, handle)
        key = (path, identity)
        with self._lock:
            entry = self._entries.get(key)
            if entry is not None:
                result, expires = entry
                if expires is None or expires > self._monotonic():
                    self._entries.move_to_end(key)
                    cached = True
                else:
                    del self._entries[key]
                    cached = False
            else:
                cached = False
            if not cached:
                future = self._inflight.get(key)
                owner = future is None
                if owner:
                    if len(self._inflight) >= self._max_inflight:
                        raise ProbeError("probe_busy")
                    future = self._inflight[key] = Future()
        if not cached:
            if owner:
                result = "probe_failed"
                try:
                    result = self._runner(path, handle)
                    if not isinstance(result, MediaMetadata):
                        raise ProbeError("invalid_metadata")
                except ProbeError as exc:
                    result = str(exc)
                except (OSError, subprocess.SubprocessError):
                    result = "probe_failed"
                finally:
                    try:
                        _verify(path, identity, handle)
                    except ProbeError:
                        result = "source_changed"
                    with self._lock:
                        if result != "source_changed":
                            expires = (self._monotonic() + self._failure_ttl
                                       if isinstance(result, str) else None)
                            self._entries[key] = (result, expires)
                            while len(self._entries) > self._max_entries:
                                self._entries.popitem(last=False)
                        del self._inflight[key]
                        future.set_result(result)
            else:
                try:
                    result = future.result(timeout=_TIMEOUT + 2)
                except TimeoutError:
                    raise ProbeError("probe_busy") from None
        _verify(path, identity, handle)
        if isinstance(result, str):
            raise ProbeError(result)
        return result
