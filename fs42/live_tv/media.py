"""Private, schedule-derived source delivery; never a path-based file server."""

import asyncio
from dataclasses import dataclass, field
from email.utils import formatdate, parsedate_to_datetime
import hashlib
import hmac
import io
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import threading
import time

from . import INTERNAL_PREFIX
from .auth import error_response, _single_header
from .playback import ChannelNotFound, UnsupportedScheduleChannel
from .probe import MediaProbeCache, ProbeError, file_identity as _identity
from .timeline import PlaybackTiming

# No HTML, SVG, arbitrary documents, or upstream proxying.
_MEDIA_TYPES = {
    ".mp4": "video/mp4", ".m4v": "video/mp4", ".mov": "video/quicktime",
    ".webm": "video/webm", ".mkv": "video/x-matroska", ".avi": "video/x-msvideo",
    ".mpeg": "video/mpeg", ".mpg": "video/mpeg", ".ts": "video/mp2t",
    ".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".aac": "audio/aac",
    ".ogg": "audio/ogg", ".opus": "audio/ogg", ".wav": "audio/wav",
    ".flac": "audio/flac", ".png": "image/png", ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg", ".gif": "image/gif", ".webp": "image/webp",
}
_ID = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
_ROUTE = re.compile(INTERNAL_PREFIX + r"/viewers/([A-Za-z0-9_-]{1,128})/media/([A-Za-z0-9_-]{1,128})\Z")
_RANGE = re.compile(rb"([0-9]{0,20})-([0-9]{0,20})\Z")
CHUNK_BYTES = 256 * 1024
RECHECK_SECONDS = 1
IDLE_TIMEOUT = 15


@dataclass(frozen=True)
class ViewerMediaContext:
    """Trusted session-registry projection, not accepted from request JSON.

    The authorizer must authenticate the scoped token, check current tune,
    parental policy, revocation and admission, and return None on denial.
    """
    viewer_id: str
    channel_number: int
    playback_revision: int
    expires_at_ms: int


@dataclass(frozen=True)
class MediaReference:
    media_id: str
    media_url: str
    valid_until_ms: int


class MediaError(Exception):
    def __init__(self, status, code, detail):
        super().__init__(detail)
        self.status, self.code, self.detail = status, code, detail


def _unavailable():
    return MediaError(503, "MEDIA_UNAVAILABLE", "Scheduled media is not available.")


def _stale():
    return MediaError(409, "STALE_REVISION", "Refresh the live playback plan.")


@dataclass(frozen=True)
class _Selection:
    context: ViewerMediaContext
    ref: MediaReference
    path: Path = field(repr=False)
    identity: tuple
    size: int
    modified: int
    mime: str
    etag: bytes
    timing: PlaybackTiming
    server_time_ms: int



def _date(header):
    if header is None:
        return None
    try:
        value = parsedate_to_datetime(header.decode("ascii"))
        return int(value.timestamp()) if value.tzinfo is not None else None
    except (ValueError, TypeError, OverflowError, UnicodeError, OSError):
        return None


def _etag_matches(header, etag, weak=False):
    if not header:
        return False
    for tag in header.split(b","):
        tag = tag.strip()
        if tag == b"*" or (tag.removeprefix(b"W/") if weak else tag) == etag:
            return True
    return False


def _range(header, size):
    """Single byte interval, inclusive. None means ignore unsupported units."""
    if header is None:
        return None
    unit, sep, value = header.partition(b"=")
    if not sep:
        raise ValueError("Malformed range")
    if unit.strip().lower() != b"bytes":
        return None
    m = _RANGE.fullmatch(value.strip())
    if not m or size == 0 or not any(m.groups()):
        raise ValueError("Unsatisfiable range")
    left, right = m.groups()
    if not left:
        suffix = int(right)
        if suffix <= 0:
            raise ValueError("Unsatisfiable range")
        return max(0, size - suffix), size - 1
    start = int(left)
    end = min(int(right), size - 1) if right else size - 1
    if start >= size or end < start:
        raise ValueError("Unsatisfiable range")
    return start, end


class MediaDelivery:
    """Stateless opaque media references bound to a current authorized plan.

    No session admission/credential creation here. Until a trusted viewer
    registry is connected, every request and issue attempt fails closed.
    """

    def __init__(self, resolver, clock, authorize_viewer=None, project_root=None, probe_cache=None, rendition_store=None):
        self._resolver = resolver
        self._clock = clock
        self._authorize_viewer = authorize_viewer
        self._root = Path(project_root or Path(__file__).resolve().parents[2])
        self._key = secrets.token_bytes(32)
        self._probe_cache = probe_cache if probe_cache is not None else MediaProbeCache()
        # Do not import or initialize rendering on service startup/raw delivery.
        self._renditions = rendition_store
        self._rendition_lock = threading.Lock()

    def _digest(self, data):
        return hmac.new(self._key, json.dumps(data, separators=(",", ":")).encode(),
                        hashlib.sha256).hexdigest()

    def _context(self, viewer_id, token):
        if not isinstance(token, bytes) or not 1 <= len(token) <= 512 or not _ID.fullmatch(viewer_id):
            raise MediaError(401, "AUTH_REQUIRED", "Viewer credential required.")
        # A callback is an internal trusted registry boundary, never a gateway
        # assertion about which viewer has tuned a channel.
        try:
            context = self._authorize_viewer(viewer_id, token) if self._authorize_viewer else None
        except Exception:
            raise MediaError(503, "SERVICE_UNAVAILABLE", "Viewer authorization unavailable.") from None
        if (not isinstance(context, ViewerMediaContext) or context.viewer_id != viewer_id
                or type(context.channel_number) is not int
                or type(context.playback_revision) is not int or context.playback_revision < 0
                or type(context.expires_at_ms) is not int
                or context.expires_at_ms <= self._clock.now().server_time_ms):
            raise MediaError(401, "AUTH_REQUIRED", "Viewer credential required.")
        return context

    def _source(self, source):
        # Server-owned plan references only. No URL/special renderer or device
        # namespace. Absolute configured libraries and symlinked media are
        # legitimate; the resolved target must itself be a supported file.
        if (not isinstance(source, str) or not source or "\x00" in source
                or source.startswith(("\\\\?\\", "\\\\.\\", "\\??\\"))
                or (":" in source and not (os.name == "nt" and re.match(r"^[A-Za-z]:[\\/]", source)
                                           and ":" not in source[2:]))):
            raise _unavailable()
        try:
            path = Path(source)
            if not path.is_absolute():
                if ".." in path.parts or path.drive or path.root:
                    raise _unavailable()
                path = self._root / path
            path = path.resolve(strict=True)
            mime = _MEDIA_TYPES.get(path.suffix.lower())
            info = path.stat()
            if mime is None or not stat.S_ISREG(info.st_mode):
                raise _unavailable()
        except (OSError, ValueError, RuntimeError):
            raise _unavailable() from None
        return path, info, mime

    def _select(self, viewer_id, token):
        context = self._context(viewer_id, token)
        try:
            lookup = self._resolver.resolve_now(context.channel_number)
        except (ChannelNotFound, UnsupportedScheduleChannel):
            raise _stale() from None
        except (OSError, sqlite3.Error, RuntimeError, ValueError, TypeError, LookupError, AttributeError):
            raise _unavailable() from None
        media = lookup.media
        if (media is None or media.is_stream or media.media_type not in {"audio", "video"}
                or lookup.status not in {"playing", "off_air"} or not lookup.schedule_revision
                or lookup.channel_number != context.channel_number):
            raise _unavailable()
        timing = media.timing
        now = lookup.server_time_ms
        if (now is None or not timing.entry_start_ms <= now < timing.valid_until_ms
                or timing.remaining_media_ms <= 0 or now >= context.expires_at_ms):
            raise _stale()
        path, info, mime = self._source(media.path)
        identity = _identity(info)
        # Include the constant-offset UTC occurrence and the entry position,
        # not live seek or the generated BRB's moving lookup-time start.
        media_id = self._digest([
            viewer_id, context.playback_revision, context.channel_number,
            lookup.schedule_revision, media.entry_index, media.is_fallback,
            timing.program_start_ms, None if media.is_fallback else timing.entry_start_ms,
            timing.valid_until_ms, timing.source_offset_ms, str(path), identity,
        ])
        etag = ('"' + self._digest([str(path), identity]) + '"').encode("ascii")
        ref = MediaReference(media_id, "/live-tv/v1/viewers/" + viewer_id + "/media/" + media_id,
                             timing.valid_until_ms)
        return _Selection(context, ref, path, identity, info.st_size,
                          int(info.st_mtime), mime, etag, timing, now)

    def issue(self, viewer_id, token):
        """Internal only: issue a source reference after current viewer authorization."""
        return self._select(viewer_id, token).ref

    def prepare(self, viewer_id, token, media_id):
        """Internal: select and prepare a compatible representation for the live entry.

        The caller supplies only a current authorized source ID. Use the
        returned URL and rendition-relative seek, not the raw source URL.
        Call on a worker thread; rendering may block.
        """
        from .rendition import (DeliveryReference, PreparedRendition, RenditionError,
                                RenditionStore, choose_delivery)
        selected = self._checked(viewer_id, token, media_id)
        timing = selected.timing
        # Use this UTC occurrence's source window, not the elapsed seek as
        # the clip start. A DST discontinuity can start partway into an entry.
        start = max(timing.source_offset_ms, timing.source_seek_ms -
                    (selected.server_time_ms - timing.entry_start_ms))
        anchor = selected.server_time_ms - (timing.source_seek_ms - start)
        with self._open(selected) as handle:
            def check():
                self._current(selected, viewer_id, token, handle, True)
            check()
            try:
                metadata = self._probe_cache.get(selected.path, selected.identity, handle)
                check()
                choice = choose_delivery(metadata, selected.path.suffix.lower(), selected.mime,
                                         start, timing.source_end_ms, timing.source_seek_ms)
                data = None
                if choice.mode != "direct":
                    with self._rendition_lock:
                        if self._renditions is None:
                            self._renditions = RenditionStore()
                    data = self._renditions.produce(selected.path, handle, choice, check)
                check()
                now = self._clock.now().server_time_ms
                seek = max(0, now - anchor)
                if seek >= choice.source_end_ms - choice.source_start_ms:
                    raise RenditionError("source_ended")
                if data is None:
                    ref = selected.ref
                else:
                    # Random per-preparation ID prevents changed bytes from
                    # ever appearing under an old validator or URL.
                    new_id = self._digest(["rendition", selected.ref.media_id, secrets.token_hex(16)])
                    ref = MediaReference(new_id, "/live-tv/v1/viewers/" + viewer_id + "/media/" + new_id,
                                         selected.ref.valid_until_ms)
                result = DeliveryReference(ref.media_id, ref.media_url, ref.valid_until_ms, choice.mode,
                                           choice.mime, choice.source_start_ms, choice.source_end_ms,
                                           anchor, seek)
                if data is not None:
                    self._renditions.put(viewer_id, PreparedRendition(selected.ref.media_id, result, data), now)
                return result
            except ProbeError as exc:
                if str(exc) == "source_changed":
                    raise _stale() from None
                check()
                raise _unavailable() from None
            except RenditionError:
                check()
                raise _unavailable() from None

    def probe(self, viewer_id, token, media_id):
        """Internal metadata lookup; authorize before even consulting the cache."""
        selected = self._checked(viewer_id, token, media_id)
        with self._open(selected) as handle:
            self._current(selected, viewer_id, token, handle, True)
            try:
                metadata = self._probe_cache.get(selected.path, selected.identity, handle)
            except ProbeError as exc:
                if str(exc) == "source_changed":
                    raise _stale() from None
                # Recheck authorization even when the probe failed.
                self._current(selected, viewer_id, token, handle, True)
                raise _unavailable() from None
            self._current(selected, viewer_id, token, handle, True)
            return metadata

    def _checked(self, viewer_id, token, media_id):
        selected = self._select(viewer_id, token)
        if not hmac.compare_digest(selected.ref.media_id, media_id):
            raise _stale()
        return selected

    @staticmethod
    def _open(selected):
        # Check identity on the descriptor itself, not a second path read.
        # NONBLOCK avoids blocking on a swapped FIFO; NOFOLLOW where supported.
        flags = (os.O_RDONLY | getattr(os, "O_BINARY", 0) |
                 getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0))
        fd = None
        try:
            fd = os.open(selected.path, flags)
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or _identity(info) != selected.identity:
                raise _stale()
            handle = os.fdopen(fd, "rb")
            fd = None
            return handle
        except OSError:
            raise _unavailable() from None
        finally:
            if fd is not None:
                os.close(fd)

    def _current(self, selected, viewer_id, token, handle, recheck):
        context = self._context(viewer_id, token)
        if (context.playback_revision != selected.context.playback_revision
                or context.channel_number != selected.context.channel_number
                or self._clock.now().server_time_ms >= selected.ref.valid_until_ms
                or _identity(os.fstat(handle.fileno())) != selected.identity):
            raise _stale()
        if recheck:
            self._checked(viewer_id, token, selected.ref.media_id)

    async def handle(self, scope, receive, send, viewer_id, media_id):
        request_id = scope["fs42.request_id"]
        method = scope["method"]
        if scope["fs42.actor"] != "viewer":
            await error_response(send, 403, "FORBIDDEN", "Viewer actor required.", request_id)
            return
        if scope.get("query_string"):
            await error_response(send, 400, "INVALID_REQUEST", "Media query parameters are not supported.", request_id)
            return
        token = _single_header(scope, b"x-fs42-session-token")
        handle = None
        representation = None
        started = False
        try:
            selected = await asyncio.to_thread(self._select, viewer_id, token)
            handle = await asyncio.to_thread(self._open, selected)
            await asyncio.to_thread(self._current, selected, viewer_id, token, handle, True)
            size, mime, etag = selected.size, selected.mime, selected.etag
            if not hmac.compare_digest(selected.ref.media_id, media_id):
                item = (self._renditions.get(viewer_id, media_id, self._clock.now().server_time_ms)
                        if self._renditions is not None else None)
                if item is None or not hmac.compare_digest(item.source_id, selected.ref.media_id):
                    raise _stale()
                representation = io.BytesIO(item.data)
                size, mime = len(item.data), item.ref.mime
                etag = ('"' + item.ref.media_id + '"').encode("ascii")
                await asyncio.to_thread(self._current, selected, viewer_id, token, handle, True)
            headers = [(b"accept-ranges", b"bytes"), (b"cache-control", b"private, no-store"),
                       (b"content-type", mime.encode("ascii")),
                       (b"x-content-type-options", b"nosniff"),
                       (b"x-fs42-request-id", request_id.encode("ascii")),
                       (b"etag", etag),
                       (b"last-modified", formatdate(selected.modified, usegmt=True).encode("ascii"))]
            def header(name):
                return _single_header(scope, name)
            status, length, start = 200, size, 0
            match = header(b"if-match")
            unmodified = _date(header(b"if-unmodified-since"))
            none_match = header(b"if-none-match")
            modified = _date(header(b"if-modified-since"))
            if ((match is not None and not _etag_matches(match, etag))
                    or (match is None and unmodified is not None and selected.modified > unmodified)):
                status, length = 412, 0
            elif (_etag_matches(none_match, etag, weak=True)
                  or (none_match is None and modified is not None and selected.modified <= modified)):
                status, length = 304, 0
            else:
                range_values = [value for name, value in scope.get("headers", ()) if name.lower() == b"range"]
                if_range = header(b"if-range")
                # Weak/date validators cannot establish a strong file version
                # here. Ignore the range and send the current full representation.
                if if_range is None or if_range == etag:
                    try:
                        if len(range_values) > 1:
                            raise ValueError("Multiple range headers")
                        interval = _range(range_values[0] if range_values else None, size)
                    except ValueError:
                        status, length = 416, 0
                        headers.append((b"content-range", f"bytes */{size}".encode()))
                    else:
                        if interval is not None:
                            start, end = interval
                            status, length = 206, end - start + 1
                            headers.append((b"content-range", f"bytes {start}-{end}/{size}".encode()))
            if status != 304:
                headers.append((b"content-length", str(length).encode("ascii")))
            if method == "HEAD" or length == 0:
                await send({"type": "http.response.start", "status": status, "headers": headers})
                started = True
                await send({"type": "http.response.body", "body": b""})
                return
            await asyncio.to_thread((representation or handle).seek, start)
            await send({"type": "http.response.start", "status": status, "headers": headers})
            started = True
            await self._stream(handle, selected, viewer_id, token, length, receive, send, representation)
        except MediaError as exc:
            if started:
                # Do not pretend a truncated Content-Length response succeeded.
                raise RuntimeError("Media transfer authorization ended.") from None
            await error_response(send, exc.status, exc.code, exc.detail, request_id,
                                 retryable=exc.status == 503)
        except (OSError, asyncio.TimeoutError):
            if started:
                raise RuntimeError("Media transfer interrupted.") from None
            await error_response(send, 503, "MEDIA_UNAVAILABLE", "Scheduled media is not available.", request_id, True)
        finally:
            if representation is not None:
                representation.close()
            if handle is not None:
                await asyncio.to_thread(handle.close)

    async def _stream(self, handle, selected, viewer_id, token, length, receive, send, representation=None):
        async def disconnected():
            while True:
                message = await receive()
                if message["type"] == "http.disconnect":
                    return
                await asyncio.sleep(0)

        async def transfer():
            remaining = length
            last_check = time.monotonic()
            while remaining:
                now = time.monotonic()
                recheck = now - last_check >= RECHECK_SECONDS
                await asyncio.to_thread(self._current, selected, viewer_id, token, handle, recheck)
                if recheck:
                    last_check = now
                data = await asyncio.to_thread((representation or handle).read, min(remaining, CHUNK_BYTES))
                if not data:
                    raise _unavailable()
                # Recheck even after a slow disk read before releasing bytes.
                now = time.monotonic()
                recheck = now - last_check >= RECHECK_SECONDS
                await asyncio.to_thread(self._current, selected, viewer_id, token, handle, recheck)
                if recheck:
                    last_check = now
                remaining -= len(data)
                await asyncio.wait_for(send({"type": "http.response.body", "body": data,
                                             "more_body": remaining > 0}), IDLE_TIMEOUT)

        watcher = asyncio.create_task(disconnected())
        writer = asyncio.create_task(transfer())
        try:
            done, _ = await asyncio.wait((watcher, writer), return_when=asyncio.FIRST_COMPLETED)
            if writer in done:
                await writer
            else:
                await watcher
        finally:
            for task in (watcher, writer):
                if not task.done():
                    task.cancel()
            await asyncio.gather(watcher, writer, return_exceptions=True)


def media_route(scope):
    if scope.get("method") not in {"GET", "HEAD"}:
        return None
    return _ROUTE.fullmatch(scope.get("path", ""))
