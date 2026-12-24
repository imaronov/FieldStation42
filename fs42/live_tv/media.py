"""Private, schedule-derived source delivery; never a path-based file server."""

import asyncio
from dataclasses import asdict, dataclass, field, replace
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
from .auth import error_response, json_response, _single_header
from .playback import ChannelNotFound, UnsupportedScheduleChannel, program_title
from .probe import MediaProbeCache, ProbeError, file_identity as _identity
from .timeline import PlaybackTiming
from .quality import QUALITY_CHOICES, RESOLUTIONS
from .resources import BandwidthBudget, ResourceLimit, TranscodeBudget
from .recovery import (MediaRecoveryGate, RecoveryBusy, RECOVERY_REASONS,
                       RECOVERY_DELIVERIES, recovery_delivery)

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
_HLS_ROUTE = re.compile(INTERNAL_PREFIX + r"/viewers/([A-Za-z0-9_-]{1,128})/hls/([A-Za-z0-9_-]{1,128})/(?:index\.m3u8|segments/([A-Za-z0-9_-]{1,128}))\Z")
_SUBTITLE_ROUTE = re.compile(INTERNAL_PREFIX + r"/viewers/([A-Za-z0-9_-]{1,128})/subtitles/([A-Za-z0-9_-]{1,128})\Z")
_RECOVERY_ROUTE = re.compile(INTERNAL_PREFIX + r"/viewers/([A-Za-z0-9_-]{1,128})/recovery\Z")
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
    quality: str = "auto"
    max_resolution: str = "original"
    audio_only: bool = False
    audio_track: int | None = None
    subtitle_track: int | None = None

    def quality_binding(self):
        return (self.quality, self.max_resolution, self.audio_only, self.audio_track, self.subtitle_track)


@dataclass(frozen=True)
class MediaReference:
    media_id: str
    media_url: str
    valid_until_ms: int


class MediaError(Exception):
    def __init__(self, status, code, detail, retry_after_ms=None):
        super().__init__(detail)
        self.status, self.code, self.detail = status, code, detail
        self.retry_after_ms = retry_after_ms


def _limit_error(exc):
    detail = ("Media bandwidth limit reached." if exc.code == "BANDWIDTH_LIMIT"
              else "Media transcode capacity reached.")
    return MediaError(429, exc.code, detail, exc.retry_after_ms)


async def _media_error_response(send, exc, request_id):
    body = {"code": exc.code, "detail": exc.detail, "request_id": request_id,
            "retryable": exc.status in (429, 503)}
    if exc.retry_after_ms is not None:
        body["retry_after_ms"] = exc.retry_after_ms
    await json_response(send, exc.status, body, request_id, retry_after_ms=exc.retry_after_ms)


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
    program_title: str
    schedule_revision: str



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

    def __init__(self, resolver, clock, authorize_viewer=None, project_root=None, probe_cache=None, rendition_store=None, hls_store=None, max_resolution="1080p", max_bitrate_kbps=8000, subtitle_store=None, recovery_gate=None, *, max_viewers=10, max_total_bandwidth_kbps=80000, max_concurrent_transcodes=3, segment_cache_mb=512):
        self._resolver = resolver
        self._clock = clock
        self._authorize_viewer = authorize_viewer
        self._root = Path(project_root or Path(__file__).resolve().parents[2])
        self._key = secrets.token_bytes(32)
        self._probe_cache = probe_cache if probe_cache is not None else MediaProbeCache()
        # Do not import or initialize rendering on service startup/raw delivery.
        self._renditions = rendition_store
        self._rendition_lock = threading.Lock()
        self._hls = hls_store
        self._subtitles = subtitle_store
        self._recovery_gate = recovery_gate if recovery_gate is not None else MediaRecoveryGate()
        if (max_resolution not in RESOLUTIONS or type(max_bitrate_kbps) is not int
                or max_bitrate_kbps < 1):
            raise ValueError("Invalid Live TV quality configuration")
        self._max_resolution = max_resolution
        self._max_bitrate_kbps = max_bitrate_kbps
        if type(segment_cache_mb) is not int or segment_cache_mb < 1:
            raise ValueError("Invalid segment cache limit")
        self._segment_cache_bytes = segment_cache_mb * 1024 * 1024
        self._transcode_budget = TranscodeBudget(max_concurrent_transcodes)
        self._bandwidth = BandwidthBudget(max_bitrate_kbps, max_total_bandwidth_kbps,
                                          max_viewers, CHUNK_BYTES)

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
                or context.expires_at_ms <= self._clock.now().server_time_ms
                or context.quality not in QUALITY_CHOICES
                or context.max_resolution not in RESOLUTIONS
                or type(context.audio_only) is not bool
                or any(i is not None and (type(i) is not int or not 0 <= i <= 2**31 - 1)
                       for i in (context.audio_track, context.subtitle_track))):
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

    def _lookup(self, context):
        try:
            lookup = self._resolver.resolve_now(context.channel_number)
        except (ChannelNotFound, UnsupportedScheduleChannel):
            raise _stale() from None
        except (OSError, sqlite3.Error, RuntimeError, ValueError, TypeError, LookupError, AttributeError):
            raise _unavailable() from None
        return lookup

    def _select(self, viewer_id, token):
        context = self._context(viewer_id, token)
        lookup = self._lookup(context)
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
            context.quality_binding(), self._max_resolution, self._max_bitrate_kbps,
            lookup.schedule_revision, media.entry_index, media.is_fallback,
            timing.program_start_ms, None if media.is_fallback else timing.entry_start_ms,
            timing.valid_until_ms, timing.source_offset_ms, str(path), identity,
        ])
        etag = ('"' + self._digest([str(path), identity]) + '"').encode("ascii")
        ref = MediaReference(media_id, "/live-tv/v1/viewers/" + viewer_id + "/media/" + media_id,
                             timing.valid_until_ms)
        return _Selection(context, ref, path, identity, info.st_size,
                          int(info.st_mtime), mime, etag, timing, now,
                          program_title(media.program_title), lookup.schedule_revision)

    def recover(self, viewer_id, token, playback_revision, reason, delivery, cancelled=None):
        """Replan from server time, not reported player position or failed URL.

        This is a read/reprepare operation, not a tune, heartbeat or session
        mutation. Run on a worker; existing preparation limits still apply.
        """
        if (type(playback_revision) is not int or playback_revision < 0
                or not isinstance(reason, str) or reason not in RECOVERY_REASONS
                or not isinstance(delivery, str) or delivery not in RECOVERY_DELIVERIES):
            raise MediaError(400, "INVALID_REQUEST", "Invalid playback recovery request.")
        original = self._context(viewer_id, token)
        if original.playback_revision != playback_revision:
            raise _stale()

        def current():
            if cancelled is not None and cancelled.is_set():
                raise MediaError(503, "MEDIA_UNAVAILABLE", "Playback recovery cancelled.")
            context = self._context(viewer_id, token)
            if (context.playback_revision != original.playback_revision
                    or context.channel_number != original.channel_number
                    or context.quality_binding() != original.quality_binding()):
                raise _stale()
            return context

        permit = self._recovery_gate.begin(viewer_id)
        try:
            selected = None
            plan = None
            status, diagnostic = "technical_difficulty", "MEDIA_UNAVAILABLE"
            mode = recovery_delivery(reason, delivery, permit.attempt)
            if self._transcode_budget.maximum == 0:
                mode = "progressive"  # direct play and remux remain available
            try:
                current()
                selected = self._select(viewer_id, token)
                current()
                prepare = self.prepare_hls if mode == "hls" else self.prepare
                plan = prepare(viewer_id, token, selected.ref.media_id, guard=current)
                current()
                self._checked(viewer_id, token, selected.ref.media_id)
                # Recompute after preparation; the returned seek never resumes
                # an old buffer or goes outside the current source window.
                now = self._clock.now().server_time_ms
                seek = max(0, now - plan.anchor_server_ms)
                if now >= plan.valid_until_ms or seek >= plan.source_end_ms - plan.source_start_ms:
                    raise _stale()
                plan = replace(plan, seek_ms=seek)
                lookup = self._lookup(current())
                self._checked(viewer_id, token, selected.ref.media_id)
                status = "off_air" if lookup.status == "off_air" else "playing"
                diagnostic = None
            except MediaError as exc:
                plan = None
                current()  # revocation or tune races are never retry states
                if exc.status not in (409, 503):
                    raise
                # Reuse the live resolver's missing/expired/build recovery;
                # no replacement database or schedule generation here.
                try:
                    lookup = self._lookup(current())
                    if lookup.status in {"building_schedule", "off_air", "tuning", "technical_difficulty"}:
                        status = lookup.status
                        diagnostic = {"building_schedule": "SCHEDULE_UNAVAILABLE",
                                      "off_air": "OFF_AIR", "tuning": "STALE_REVISION",
                                      "technical_difficulty": "MEDIA_UNAVAILABLE"}[status]
                    elif exc.status == 409:
                        status, diagnostic = "tuning", "STALE_REVISION"
                except MediaError:
                    current()
            current()
            now = self._clock.now().server_time_ms
            if plan is not None:
                seek = max(0, now - plan.anchor_server_ms)
                if now >= plan.valid_until_ms or seek >= plan.source_end_ms - plan.source_start_ms:
                    plan, status, diagnostic = None, "tuning", "STALE_REVISION"
                else:
                    plan = replace(plan, seek_ms=seek)
            program = None
            if plan is not None:
                program = {"title": "Off air" if status == "off_air" else selected.program_title,
                           "schedule_revision": selected.schedule_revision,
                           "program_start_ms": selected.timing.program_start_ms,
                           "program_end_ms": selected.timing.program_end_ms}
            return {"status": status, "diagnostic_code": diagnostic,
                    "playback_revision": playback_revision, "server_time_ms": now,
                    "retry_after_ms": permit.retry_after_ms, "attempted_delivery": mode,
                    "program": program,
                    "plan": asdict(plan) if plan is not None else None}
        finally:
            self._recovery_gate.finish(viewer_id, permit)

    async def handle_recovery(self, scope, receive, send, viewer_id):
        request_id = scope["fs42.request_id"]
        if scope["fs42.actor"] != "viewer":
            await error_response(send, 403, "FORBIDDEN", "Viewer actor required.", request_id)
            return
        token = _single_header(scope, b"x-fs42-session-token")
        try:
            # Reject unauthorized requests before parsing a body.
            await asyncio.to_thread(self._context, viewer_id, token)
            if scope.get("query_string"):
                raise ValueError
            disconnected_body = object()
            async def read_body():
                body = bytearray()
                while True:
                    message = await receive()
                    if message["type"] == "http.disconnect":
                        return disconnected_body
                    chunk = message.get("body", b"")
                    if len(body) + len(chunk) > 512:
                        raise ValueError
                    body.extend(chunk)
                    if not message.get("more_body", False):
                        return json.loads(body)
            data = await asyncio.wait_for(read_body(), 2)
            if data is disconnected_body:
                return
            if not isinstance(data, dict) or set(data) != {"playback_revision", "reason", "delivery"}:
                raise ValueError
            cancelled = threading.Event()
            async def disconnected():
                while True:
                    if (await receive())["type"] == "http.disconnect":
                        return
                    await asyncio.sleep(0)
            worker = asyncio.create_task(asyncio.to_thread(
                self.recover, viewer_id, token, data["playback_revision"],
                data["reason"], data["delivery"], cancelled))
            watcher = asyncio.create_task(disconnected())
            try:
                done, _ = await asyncio.wait((worker, watcher), return_when=asyncio.FIRST_COMPLETED)
                if watcher in done:
                    return
                result = worker.result()
                await json_response(send, 200, result, request_id)
            finally:
                cancelled.set()
                watcher.cancel()
                await asyncio.gather(worker, watcher, return_exceptions=True)
        except RecoveryBusy as exc:
            await json_response(send, 429, {"code": "RATE_LIMITED", "detail": "Playback recovery is busy.",
                                "request_id": request_id, "retryable": True,
                                "retry_after_ms": exc.retry_after_ms}, request_id)
        except MediaError as exc:
            await _media_error_response(send, exc, request_id)
        except (ValueError, UnicodeError, RecursionError, asyncio.TimeoutError):
            await error_response(send, 400, "INVALID_REQUEST", "Invalid playback recovery request.", request_id)

    def issue(self, viewer_id, token):
        """Internal only: issue a source reference after current viewer authorization."""
        return self._select(viewer_id, token).ref

    @staticmethod
    def _source_window(selected):
        timing = selected.timing
        # UTC occurrence, not elapsed seek; DST can start partway into an entry.
        start = max(timing.source_offset_ms, timing.source_seek_ms -
                    (selected.server_time_ms - timing.entry_start_ms))
        anchor = selected.server_time_ms - (timing.source_seek_ms - start)
        return start, anchor

    def _choose(self, selected, metadata, start):
        from .rendition import choose_delivery
        context, timing = selected.context, selected.timing
        return choose_delivery(metadata, selected.path.suffix.lower(), selected.mime,
                               start, timing.source_end_ms, timing.source_seek_ms,
                               quality=context.quality, max_resolution=self._max_resolution,
                               viewer_max=context.max_resolution, max_bitrate_kbps=self._max_bitrate_kbps,
                               audio_only=context.audio_only, audio_track=context.audio_track,
                               subtitle_track=context.subtitle_track)

    def tracks(self, viewer_id, token, media_id):
        """Safe stream choices for an authorized current source."""
        from .probe import available_tracks
        return available_tracks(self.probe(viewer_id, token, media_id))

    def _prepare_subtitle(self, selected, viewer_id, handle, choice, check):
        if choice.subtitle_index is None:
            return None
        from .subtitles import SubtitleAsset, SubtitleStore
        with self._rendition_lock:
            if self._subtitles is None:
                self._subtitles = SubtitleStore()
        data = self._subtitles.produce(selected.path, handle, choice, check)
        check()
        new_id = self._digest(["subtitle", selected.ref.media_id, secrets.token_hex(16)])
        now = self._clock.now().server_time_ms
        self._subtitles.put(viewer_id, SubtitleAsset(selected.ref.media_id, new_id,
                            selected.ref.valid_until_ms, data), now)
        return "/live-tv/v1/viewers/" + viewer_id + "/subtitles/" + new_id

    def prepare_hls(self, viewer_id, token, media_id, *, guard=None):
        """Prepare a private, immutable entry playlist; generate segments lazily."""
        from .hls import HLSReference, HLSStore, make_plan
        from .rendition import RenditionError
        selected = self._checked(viewer_id, token, media_id)
        if self._transcode_budget.maximum == 0:
            raise _limit_error(ResourceLimit("TRANSCODE_LIMIT"))
        start, anchor = self._source_window(selected)
        with self._open(selected) as handle:
            def check():
                if guard is not None:
                    guard()
                self._current(selected, viewer_id, token, handle, True)
            check()
            try:
                metadata = self._probe_cache.get(selected.path, selected.identity, handle)
                check()
                choice = self._choose(selected, metadata, start)
                if metadata.duration_ms is None or choice.mime.startswith("image/"):
                    raise RenditionError("unsupported_hls_source")
                subtitle_url = self._prepare_subtitle(selected, viewer_id, handle, choice, check)
                check()
                now = self._clock.now().server_time_ms
                seek = max(0, now - anchor)
                if seek >= choice.source_end_ms - start:
                    raise RenditionError("source_ended")
                new_id = self._digest(["hls", selected.ref.media_id, secrets.token_hex(16)])
                ref = HLSReference(new_id, "/live-tv/v1/viewers/" + viewer_id + "/hls/" +
                                   new_id + "/index.m3u8", selected.ref.valid_until_ms,
                                   start, choice.source_end_ms, anchor, seek,
                                   quality=choice.quality.name,
                                   audio_only=choice.video_index is None,
                                   audio_track=choice.audio_index, subtitle_track=choice.subtitle_index,
                                   subtitle_url=subtitle_url)
                plan = make_plan(selected.ref.media_id, ref, choice.video_index,
                                 choice.audio_index, self._digest, choice.quality)
                with self._rendition_lock:
                    if self._hls is None:
                        self._hls = HLSStore(max_bytes=self._segment_cache_bytes,
                                             budget=self._transcode_budget)
                check()
                self._hls.put_plan(viewer_id, plan, now)
                return ref
            except ProbeError as exc:
                if str(exc) == "source_changed":
                    raise _stale() from None
                check()
                raise _unavailable() from None
            except RenditionError:
                check()
                raise _unavailable() from None

    def prepare(self, viewer_id, token, media_id, *, guard=None):
        """Internal: select and prepare a compatible representation for the live entry.

        The caller supplies only a current authorized source ID. Use the
        returned URL and rendition-relative seek, not the raw source URL.
        Call on a worker thread; rendering may block.
        """
        from .rendition import (DeliveryReference, PreparedRendition, RenditionError,
                                RenditionStore)
        selected = self._checked(viewer_id, token, media_id)
        start, anchor = self._source_window(selected)
        with self._open(selected) as handle:
            def check():
                if guard is not None:
                    guard()
                self._current(selected, viewer_id, token, handle, True)
            check()
            try:
                metadata = self._probe_cache.get(selected.path, selected.identity, handle)
                check()
                choice = self._choose(selected, metadata, start)
                data = None
                if choice.mode != "direct":
                    if choice.mode == "transcode" and self._transcode_budget.maximum == 0:
                        raise ResourceLimit("TRANSCODE_LIMIT")
                    with self._rendition_lock:
                        if self._renditions is None:
                            self._renditions = RenditionStore(budget=self._transcode_budget)
                    data = self._renditions.produce(selected.path, handle, choice, check)
                subtitle_url = self._prepare_subtitle(selected, viewer_id, handle, choice, check)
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
                                           anchor, seek, choice.quality.name,
                                           choice.video_index is None, choice.audio_index,
                                           choice.subtitle_index, subtitle_url)
                if data is not None:
                    self._renditions.put(viewer_id, PreparedRendition(selected.ref.media_id, result, data), now)
                return result
            except ProbeError as exc:
                if str(exc) == "source_changed":
                    raise _stale() from None
                check()
                raise _unavailable() from None
            except ResourceLimit as exc:
                check()
                raise _limit_error(exc) from None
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
                or context.quality_binding() != selected.context.quality_binding()
                or self._clock.now().server_time_ms >= selected.ref.valid_until_ms
                or _identity(os.fstat(handle.fileno())) != selected.identity):
            raise _stale()
        if recheck:
            self._checked(viewer_id, token, selected.ref.media_id)

    async def _segment_bytes(self, selected, viewer_id, token, handle, plan, segment, receive):
        from .rendition import RenditionError
        cancelled = threading.Event()

        def check():
            if cancelled.is_set():
                raise RenditionError("segment_cancelled")
            self._current(selected, viewer_id, token, handle, True)

        async def disconnected():
            while True:
                message = await receive()
                if message["type"] == "http.disconnect":
                    return
                await asyncio.sleep(0)

        worker = asyncio.create_task(asyncio.to_thread(
            self._hls.get_segment, selected.path, selected.identity, handle, plan, segment, check))
        watcher = asyncio.create_task(disconnected())
        try:
            done, _ = await asyncio.wait((worker, watcher), return_when=asyncio.FIRST_COMPLETED)
            if watcher in done:
                cancelled.set()
                return None
            return worker.result()
        except ResourceLimit as exc:
            self._current(selected, viewer_id, token, handle, True)
            raise _limit_error(exc) from None
        except RenditionError:
            self._current(selected, viewer_id, token, handle, True)
            raise _unavailable() from None
        finally:
            cancelled.set()
            watcher.cancel()
            # Keep verified descriptor alive until the worker has terminated.
            await asyncio.gather(worker, watcher, return_exceptions=True)

    async def handle(self, scope, receive, send, viewer_id, media_id, segment_id=None, *, hls=False, subtitle=False):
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
            playlist = hls and segment_id is None
            if subtitle:
                item = (self._subtitles.get(viewer_id, media_id, self._clock.now().server_time_ms)
                        if self._subtitles is not None else None)
                if item is None or not hmac.compare_digest(item.source_id, selected.ref.media_id):
                    raise _stale()
                representation = io.BytesIO(item.data)
                size, mime = len(item.data), "text/vtt; charset=utf-8"
                etag = ('"' + hashlib.sha256(item.data).hexdigest() + '"').encode("ascii")
                await asyncio.to_thread(self._current, selected, viewer_id, token, handle, True)
            elif hls:
                plan = (self._hls.plan(viewer_id, media_id, self._clock.now().server_time_ms)
                        if self._hls is not None else None)
                if plan is None or not hmac.compare_digest(plan.source_id, selected.ref.media_id):
                    raise _stale()
                if playlist:
                    data = plan.playlist()
                    mime = "application/vnd.apple.mpegurl"
                    etag = ('"' + hashlib.sha256(data).hexdigest() + '"').encode("ascii")
                else:
                    segment = plan.segment(segment_id)
                    if segment is None:
                        raise _stale()
                    item = await self._segment_bytes(selected, viewer_id, token, handle, plan, segment, receive)
                    if item is None:
                        return  # client disconnected during preparation
                    data, etag, mime = item.data, item.etag, "video/mp2t"
                representation = io.BytesIO(data)
                size = len(data)
                await asyncio.to_thread(self._current, selected, viewer_id, token, handle, True)
            elif not hmac.compare_digest(selected.ref.media_id, media_id):
                item = (self._renditions.get(viewer_id, media_id, self._clock.now().server_time_ms)
                        if self._renditions is not None else None)
                if item is None or not hmac.compare_digest(item.source_id, selected.ref.media_id):
                    raise _stale()
                representation = io.BytesIO(item.data)
                size, mime = len(item.data), item.ref.mime
                etag = ('"' + item.ref.media_id + '"').encode("ascii")
                await asyncio.to_thread(self._current, selected, viewer_id, token, handle, True)
            headers = [(b"accept-ranges", b"none" if playlist else b"bytes"), (b"cache-control", b"private, no-store"),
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
                if not playlist and (if_range is None or if_range == etag):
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
            first_debit = min(length, self._bandwidth.chunk_bytes)
            try:
                await self._bandwidth.consume(viewer_id, first_debit, timeout=1)
            except ResourceLimit as exc:
                await asyncio.to_thread(self._current, selected, viewer_id, token, handle, True)
                raise _limit_error(exc) from None
            await asyncio.to_thread(self._current, selected, viewer_id, token, handle, True)
            await send({"type": "http.response.start", "status": status, "headers": headers})
            started = True
            await self._stream(handle, selected, viewer_id, token, length, receive, send, representation, first_debit)
        except MediaError as exc:
            if started:
                # Do not pretend a truncated Content-Length response succeeded.
                raise RuntimeError("Media transfer authorization ended.") from None
            await _media_error_response(send, exc, request_id)
        except (OSError, asyncio.TimeoutError):
            if started:
                raise RuntimeError("Media transfer interrupted.") from None
            await error_response(send, 503, "MEDIA_UNAVAILABLE", "Scheduled media is not available.", request_id, True)
        finally:
            if representation is not None:
                representation.close()
            if handle is not None:
                await asyncio.to_thread(handle.close)

    async def _stream(self, handle, selected, viewer_id, token, length, receive, send, representation=None, first_debit=0):
        async def disconnected():
            while True:
                message = await receive()
                if message["type"] == "http.disconnect":
                    return
                await asyncio.sleep(0)

        async def transfer():
            remaining = length
            prepaid = first_debit
            last_check = time.monotonic()
            while remaining:
                now = time.monotonic()
                recheck = now - last_check >= RECHECK_SECONDS
                await asyncio.to_thread(self._current, selected, viewer_id, token, handle, recheck)
                if recheck:
                    last_check = now
                data = await asyncio.to_thread((representation or handle).read, min(remaining, self._bandwidth.chunk_bytes))
                if not data:
                    raise _unavailable()
                additional = max(0, len(data) - prepaid)
                prepaid = max(0, prepaid - len(data))
                if additional:
                    try:
                        await self._bandwidth.consume(viewer_id, additional, timeout=IDLE_TIMEOUT)
                    except ResourceLimit as exc:
                        raise _limit_error(exc) from None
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


def recovery_route(scope):
    if scope.get("method") != "POST":
        return None
    return _RECOVERY_ROUTE.fullmatch(scope.get("path", ""))


def media_route(scope):
    if scope.get("method") not in {"GET", "HEAD"}:
        return None
    return _ROUTE.fullmatch(scope.get("path", ""))

def subtitle_route(scope):
    if scope.get("method") not in {"GET", "HEAD"}:
        return None
    return _SUBTITLE_ROUTE.fullmatch(scope.get("path", ""))


def hls_route(scope):
    method = scope.get("method")
    if method not in {"GET", "HEAD"}:
        return None
    match = _HLS_ROUTE.fullmatch(scope.get("path", ""))
    if match is not None and (method == "GET" or match.group(3) is not None):
        return match
    return None
