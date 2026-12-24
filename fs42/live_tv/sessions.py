"""Process-local viewer admission and scoped credential authorization."""

import asyncio
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
import hashlib
import hmac
import json
import math
import re
import secrets
import threading
import time

from fs42.remote_commands import ChannelAction, ChannelCommand

from . import INTERNAL_PREFIX
from .auth import _single_header, error_response, json_response
from .media import ViewerMediaContext
from .playback import ChannelNotFound, UnsupportedScheduleChannel


_STATE = re.compile(INTERNAL_PREFIX + r"/viewers/([A-Za-z0-9_-]{1,128})/state\Z")
_COMMAND = re.compile(INTERNAL_PREFIX + r"/viewers/([A-Za-z0-9_-]{1,128})/commands\Z")
_HEARTBEAT = re.compile(INTERNAL_PREFIX + r"/viewers/([A-Za-z0-9_-]{1,128})/heartbeat\Z")
_CHANNELS = re.compile(INTERNAL_PREFIX + r"/viewers/([A-Za-z0-9_-]{1,128})/channels\Z")
_DELETE = re.compile(INTERNAL_PREFIX + r"/viewers/([A-Za-z0-9_-]{1,128})\Z")
_COMMAND_ID = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
_DIAGNOSTIC_CODE = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")
_DIAGNOSTIC_NUMBERS = {"buffered_ms", "position_ms", "dropped_frames", "width", "height", "bitrate_kbps"}
_PLAYER_STATES = {"idle", "loading", "ready", "playing", "paused", "buffering", "waiting", "stalled",
                  "seeking", "ended", "error", "tuning", "building_schedule", "off_air", "locked",
                  "unsupported", "technical_difficulty", "disconnected"}
_DELIVERIES = {"direct", "hls", "progressive", "interactive", "none", "remux", "transcode"}
COMMAND_RETRY_SECONDS = 60
MAX_COMMAND_HISTORY = 128
_BOOL_HINTS = {"hls", "range", "audio_only", "native_volume", "fullscreen"}
_NUMBER_HINTS = {"viewport_width", "viewport_height", "device_pixel_ratio"}


class SessionError(Exception):
    def __init__(self, status, code, detail, **metadata):
        self.status, self.code, self.detail = status, code, detail
        self.metadata = metadata


def _invalid():
    return SessionError(400, "INVALID_REQUEST", "Invalid viewer creation request.")


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON field")
        result[key] = value
    return result


def _text(value, limit):
    return (isinstance(value, str) and len(value) <= limit
            and all(ch.isprintable() for ch in value))


def validate_create(data):
    if not isinstance(data, dict) or set(data) - {"channel_number", "device_name", "capabilities"}:
        raise _invalid()
    if "channel_number" in data and (type(data["channel_number"]) is not int
                                     or not -(2**31) <= data["channel_number"] < 2**31):
        raise _invalid()
    if "device_name" in data and not _text(data["device_name"], 80):
        raise _invalid()
    hints = data.get("capabilities", {})
    if not isinstance(hints, dict) or set(hints) - (_BOOL_HINTS | _NUMBER_HINTS | {"codecs"}):
        raise _invalid()
    for key, value in hints.items():
        if key in _BOOL_HINTS and type(value) is not bool:
            raise _invalid()
        if key in _NUMBER_HINTS and (type(value) not in (int, float) or not 0 < value <= 100000
                                     or not math.isfinite(value)):
            raise _invalid()
        if key == "codecs" and (not isinstance(value, list) or len(value) > 32
                                or not all(_text(codec, 128) for codec in value)):
            raise _invalid()
    return data


def validate_command(data):
    """Validate the existing envelope and shared tuning intent."""
    if (not isinstance(data, dict) or set(data) != {"command_id", "expected_playback_revision", "action", "args"}
            or not isinstance(data["command_id"], str) or not _COMMAND_ID.fullmatch(data["command_id"])
            or type(data["expected_playback_revision"]) is not int
            or not 0 <= data["expected_playback_revision"] < 2**63
            ):
        raise SessionError(400, "INVALID_REQUEST", "Invalid tuning command.")
    try:
        ChannelCommand.from_viewer(data["action"], data["args"])
    except ValueError as error:
        raise SessionError(400, "INVALID_REQUEST", str(error)) from None
    return data


def validate_heartbeat(data):
    """Bound optional browser reports; never treat them as playback authority."""
    def invalid():
        return SessionError(400, "INVALID_REQUEST", "Invalid viewer heartbeat.")

    if not isinstance(data, dict) or set(data) - {"last_event_sequence", "playback_revision", "diagnostics"}:
        raise invalid()
    for key in ("last_event_sequence", "playback_revision"):
        if key in data and (type(data[key]) is not int or not 0 <= data[key] < 2**63):
            raise invalid()
    diagnostics = data.get("diagnostics", {})
    if not isinstance(diagnostics, dict) or set(diagnostics) - (_DIAGNOSTIC_NUMBERS | {"player_state", "delivery", "last_error_code"}):
        raise invalid()
    for key, value in diagnostics.items():
        if key in _DIAGNOSTIC_NUMBERS:
            if type(value) not in (int, float) or not 0 <= value <= 2**53 - 1 or not math.isfinite(value):
                raise invalid()
        elif key == "player_state":
            if not isinstance(value, str) or value not in _PLAYER_STATES:
                raise invalid()
        elif key == "delivery":
            if not isinstance(value, str) or value not in _DELIVERIES:
                raise invalid()
        elif not isinstance(value, str) or not _DIAGNOSTIC_CODE.fullmatch(value):
            raise invalid()
    return data


@dataclass(frozen=True)
class ViewerSession:
    viewer_id: str
    token_digest: bytes = field(repr=False)
    created_at_ms: int
    expires_at_ms: int
    channel_number: int | None
    device_name: str
    audio_only: bool
    idle_deadline: float = field(repr=False)
    operation_lock: object = field(default_factory=threading.Lock, repr=False, compare=False)
    playback_revision: int = 0
    previous_channel_number: int | None = None
    state_version: int = 0
    event_sequence: int = 0
    command_history: dict = field(default_factory=dict, repr=False, compare=False)
    last_heartbeat_ms: int | None = None
    last_event_sequence: int | None = None
    diagnostics: dict = field(default_factory=dict, repr=False, compare=False)


class ViewerRegistry:
    def __init__(self, clock, resolver, instance_id, *, allow_new_connections=True,
                 max_viewers=10, session_timeout_seconds=60):
        if (type(max_viewers) is not int or max_viewers < 1 or
                type(session_timeout_seconds) is not int or session_timeout_seconds < 1 or
                type(allow_new_connections) is not bool):
            raise ValueError("Invalid viewer admission limits")
        self.clock, self.resolver, self.instance_id = clock, resolver, instance_id
        self.allow_new_connections = allow_new_connections
        self.max_viewers = max_viewers
        self.timeout_ms = session_timeout_seconds * 1000
        self._sessions = {}
        self._lock = threading.Lock()
        self._command_key = secrets.token_bytes(32)
        self._monotonic = time.monotonic
        self._lease_clock = time.monotonic

    def _locked(self, channel):
        return channel is not None and self.resolver.viewer_channel_locked(channel)

    def _expired(self, session, now, elapsed):
        # Wall time supplies the contract's epoch expiry; a monotonic guard
        # prevents a backwards host-clock correction extending an idle lease.
        return session.expires_at_ms <= now or session.idle_deadline <= elapsed

    def _reap_locked(self, now):
        elapsed = self._lease_clock()
        expired = [key for key, session in self._sessions.items() if self._expired(session, now, elapsed)]
        for key in expired:
            del self._sessions[key]
        return len(expired)

    def reap_expired(self):
        """Periodic cleanup; authorization also rejects expiry without waiting for it."""
        with self._lock:
            return self._reap_locked(self.clock.now().server_time_ms)

    def create(self, data):
        data = validate_create(data)
        if not self.allow_new_connections:
            raise SessionError(503, "ADMISSION_CLOSED", "New viewer connections are disabled.")
        channel = data.get("channel_number")
        try:
            locked = self._locked(channel)
        except ChannelNotFound:
            raise SessionError(404, "NOT_FOUND", "Unknown channel.") from None
        except UnsupportedScheduleChannel:
            raise SessionError(400, "INVALID_REQUEST", "Unsupported initial channel.") from None
        with self._lock:
            now = self.clock.now().server_time_ms
            self._reap_locked(now)
            if len(self._sessions) >= self.max_viewers:
                raise SessionError(429, "VIEWER_LIMIT", "Viewer capacity reached.")
            viewer_id = secrets.token_urlsafe(24)
            while viewer_id in self._sessions:
                viewer_id = secrets.token_urlsafe(24)
            token = secrets.token_urlsafe(32)
            session = ViewerSession(viewer_id, hashlib.sha256(token.encode("ascii")).digest(),
                                    now, now + self.timeout_ms, channel, data.get("device_name", ""),
                                    data.get("capabilities", {}).get("audio_only", False),
                                    self._lease_clock() + self.timeout_ms / 1000)
            self._sessions[viewer_id] = session
        return {"viewer_id": viewer_id, "state": self._state(session, now, locked),
                "heartbeat_interval_ms": max(1, min(15000, self.timeout_ms // 3)),
                "expires_at_ms": session.expires_at_ms,
                "credential": {"token": token, "expires_at_ms": session.expires_at_ms}}

    def _authenticated_locked(self, viewer_id, token):
        if not isinstance(token, bytes) or not 1 <= len(token) <= 512:
            return None
        digest = hashlib.sha256(token).digest()
        session = self._sessions.get(viewer_id)
        if session is None or not hmac.compare_digest(session.token_digest, digest):
            return None
        if self._expired(session, self.clock.now().server_time_ms, self._lease_clock()):
            del self._sessions[viewer_id]
            return None
        return session

    def _require_session(self, viewer_id, token):
        with self._lock:
            if self._authenticated_locked(viewer_id, token) is None:
                raise SessionError(401, "AUTH_REQUIRED", "Viewer credential required.")

    @contextmanager
    def _session_operation(self, viewer_id, token):
        """Serialize one viewer, never hold the registry lock while waiting.

        Admission and expiry own the registry lock; configuration/policy
        checks can be slow and must not block other viewers' operations.
        """
        with self._lock:
            session = self._authenticated_locked(viewer_id, token)
            if session is None:
                raise SessionError(401, "AUTH_REQUIRED", "Viewer credential required.")
            operation_lock = session.operation_lock
        with operation_lock:
            with self._lock:
                session = self._authenticated_locked(viewer_id, token)
                if session is None or session.operation_lock is not operation_lock:
                    raise SessionError(401, "AUTH_REQUIRED", "Viewer credential required.")
            yield session

    def _finish_operation(self, session, updated=None):
        """Recheck membership and both expiry clocks before read/commit.

        The idle reaper can delete a viewer while its policy check runs.
        Never revive a removed record or commit over another session.
        """
        with self._lock:
            current = self._sessions.get(session.viewer_id)
            if current is not session:
                raise SessionError(401, "AUTH_REQUIRED", "Viewer credential required.")
            if self._expired(session, self.clock.now().server_time_ms, self._lease_clock()):
                del self._sessions[session.viewer_id]
                raise SessionError(401, "AUTH_REQUIRED", "Viewer credential required.")
            if updated is not None:
                self._sessions[session.viewer_id] = updated

    def authorize_media(self, viewer_id, token):
        try:
            with self._session_operation(viewer_id, token) as session:
                if session.channel_number is None:
                    return None
                if self._locked(session.channel_number):
                    return None
                self._finish_operation(session)
                return ViewerMediaContext(viewer_id, session.channel_number, session.playback_revision,
                                          session.expires_at_ms, audio_only=session.audio_only)
        except (SessionError, ChannelNotFound, UnsupportedScheduleChannel):
            return None

    def _state(self, session, now, locked):
        # Admission does not prepare media or mutate the schedule. A tuned,
        # unlocked viewer obtains its current plan using existing recovery.
        return {"viewer_id": session.viewer_id, "instance_id": self.instance_id,
                "state_version": session.state_version, "playback_revision": session.playback_revision,
                "event_sequence": session.event_sequence, "server_time_ms": now, "expires_at_ms": session.expires_at_ms,
                "channel_number": session.channel_number, "previous_channel_number": session.previous_channel_number,
                "status": "locked" if locked else "tuning", "locked": locked,
                "volume": 1.0, "muted": False, "quality": "auto", "plan": None}

    def state(self, viewer_id, token):
        with self._session_operation(viewer_id, token) as session:
            try:
                locked = self._locked(session.channel_number)
            except (ChannelNotFound, UnsupportedScheduleChannel):
                locked = True  # fail closed if the station disappears or changes type
            now = self.clock.now().server_time_ms
            self._finish_operation(session)
            return self._state(session, now, locked)

    def channels(self, viewer_id, token):
        with self._session_operation(viewer_id, token) as session:
            result = self.resolver.viewer_channel_list()
            reading = self.clock.now()
            revision = session.playback_revision
            self._finish_operation(session)
        # Optional guide disk reads must not hold the tune/heartbeat operation
        # lock. Reauthorize and recheck the revision and station policy before
        # returning any metadata, even if a viewer expired during the read.
        guide = self.resolver.viewer_program_guide(result, reading)
        original = {c["channel_number"]: c for c in result}
        rows = {r["channel_number"]: r for r in guide}
        with self._session_operation(viewer_id, token) as session:
            if session.playback_revision != revision:
                raise SessionError(409, "STALE_REVISION", "Refresh the channel guide.")
            result = self.resolver.viewer_channel_list()
            guide = []
            for channel in result:
                number = channel["channel_number"]
                if not channel["locked"] and original.get(number) == channel and number in rows:
                    guide.append(rows[number])
                else:
                    guide.append({"channel_number": number, "current": None, "upcoming": [],
                                  "status": "locked" if channel["locked"] else "unavailable"})
            self._finish_operation(session)
            return {"channels": result, "guide": guide, "server_time_ms": reading.server_time_ms,
                    "viewer_id": session.viewer_id, "instance_id": self.instance_id,
                    "playback_revision": session.playback_revision}

    def close(self, viewer_id, token):
        with self._session_operation(viewer_id, token) as session:
            with self._lock:
                if self._authenticated_locked(viewer_id, token) is not session:
                    raise SessionError(401, "AUTH_REQUIRED", "Viewer credential required.")
                del self._sessions[viewer_id]

    def heartbeat(self, viewer_id, token, data):
        """Renew only a live authenticated viewer and return the current snapshot.

        Client revision/sequence/diagnostics are observations, never commands,
        a source of time, or a request to resume an old plan.
        """
        with self._session_operation(viewer_id, token) as session:
            report = validate_heartbeat(data)
            try:
                locked = self._locked(session.channel_number)
            except (ChannelNotFound, UnsupportedScheduleChannel):
                locked = True
            now = self.clock.now().server_time_ms
            elapsed = self._lease_clock()
            acknowledged = session.last_event_sequence
            observed = report.get("last_event_sequence")
            if observed is not None and observed <= session.event_sequence:
                acknowledged = observed if acknowledged is None else max(acknowledged, observed)
            diagnostics = {} if locked else session.diagnostics
            # Ignore telemetry from another playback revision, even though a
            # stale client is allowed to renew and get the current state.
            if ("diagnostics" in report and report.get("playback_revision", session.playback_revision)
                    == session.playback_revision and not locked):
                diagnostics = dict(report["diagnostics"])
            renewed = now + self.timeout_ms
            changed = renewed != session.expires_at_ms
            updated = replace(session, expires_at_ms=renewed,
                              idle_deadline=elapsed + self.timeout_ms / 1000,
                              last_heartbeat_ms=now,
                              last_event_sequence=acknowledged, diagnostics=diagnostics,
                              state_version=session.state_version + int(changed),
                              event_sequence=session.event_sequence + int(changed))
            self._finish_operation(session, updated)
            return self._state(updated, now, locked)

    def _target_channel(self, session, command):
        channel, action = session.channel_number, command.action
        if action == ChannelAction.TUNE:
            return command.channel_number
        if action == ChannelAction.PREVIOUS:
            if session.previous_channel_number is None:
                raise SessionError(400, "INVALID_REQUEST", "No previous channel.")
            return session.previous_channel_number
        numbers = self.resolver.viewer_channels()
        if not numbers:
            raise SessionError(404, "NOT_FOUND", "No available channels.")
        if action == ChannelAction.UP:
            return next((n for n in numbers if channel is None or n > channel), numbers[0])
        return next((n for n in reversed(numbers) if channel is None or n < channel), numbers[-1])

    def command(self, viewer_id, token, data):
        # Authentication, revision comparison, dedup and mutation are one
        # per-viewer critical section. No schedule query or media work here.
        with self._session_operation(viewer_id, token) as session:
            command = validate_command(data)
            command_id = command["command_id"]
            digest = hmac.digest(self._command_key, json.dumps(command, sort_keys=True,
                                 separators=(",", ":")).encode(), "sha256")
            mono = self._monotonic()
            history = session.command_history
            for key in list(history):
                if mono - history[key][0] >= COMMAND_RETRY_SECONDS:
                    del history[key]
            if command_id in history:
                _, prior_digest, result = history[command_id]
                if not hmac.compare_digest(digest, prior_digest):
                    raise SessionError(409, "COMMAND_CONFLICT", "Command identifier already used.")
                self._finish_operation(session)
                return dict(result)
            if command["expected_playback_revision"] != session.playback_revision:
                raise SessionError(409, "STALE_REVISION", "Refresh viewer state.",
                                   state_version=session.state_version, playback_revision=session.playback_revision)
            if len(history) >= MAX_COMMAND_HISTORY:
                raise SessionError(429, "RATE_LIMITED", "Viewer command history is full.")
            channel = self._target_channel(session, ChannelCommand.from_viewer(command["action"], command["args"]))
            try:
                locked = self._locked(channel)
            except ChannelNotFound:
                raise SessionError(404, "NOT_FOUND", "Unknown channel.") from None
            except UnsupportedScheduleChannel:
                raise SessionError(400, "INVALID_REQUEST", "Unsupported tuning channel.") from None
            previous = (session.channel_number if channel != session.channel_number
                        else session.previous_channel_number)
            updated = replace(session, channel_number=channel, previous_channel_number=previous,
                              state_version=session.state_version + 1, playback_revision=session.playback_revision + 1,
                              event_sequence=session.event_sequence + 1, diagnostics={})
            result = {"command_id": command_id, "accepted": True, "state_version": updated.state_version,
                      "playback_revision": updated.playback_revision, "event_sequence": updated.event_sequence,
                      "status": "locked" if locked else "tuning"}
            self._finish_operation(session, updated)
            history[command_id] = (mono, digest, result)
            return dict(result)

    async def handle(self, scope, receive, send, viewer_id=None, *, command=False, heartbeat=False, channels=False, close=False):
        request_id = scope["fs42.request_id"]
        actor = "admission" if viewer_id is None else "viewer"
        if scope["fs42.actor"] != actor:
            await error_response(send, 403, "FORBIDDEN", "Incorrect session actor.", request_id)
            return
        try:
            if scope.get("query_string"):
                raise _invalid()
            token = _single_header(scope, b"x-fs42-session-token")
            if close:
                await asyncio.to_thread(self.close, viewer_id, token)
                await send({"type": "http.response.start", "status": 204, "headers": [(b"cache-control", b"no-store")]})
                await send({"type": "http.response.body", "body": b""})
                return
            if channels:
                result = await asyncio.to_thread(self.channels, viewer_id, token)
                await json_response(send, 200, result, request_id)
                return
            if viewer_id is not None and not (command or heartbeat):
                result = await asyncio.to_thread(self.state, viewer_id,
                                                 token)
                await json_response(send, 200, result, request_id)
                return
            if command or heartbeat:
                # Authenticate before consuming the bounded JSON body, and
                # again under the mutation lock after body parsing.
                await asyncio.to_thread(self._require_session, viewer_id, token)

            async def read_body():
                body = bytearray()
                while True:
                    message = await receive()
                    if message["type"] == "http.disconnect":
                        return None
                    chunk = message.get("body", b"")
                    if len(body) + len(chunk) > 65536:
                        raise _invalid()
                    body.extend(chunk)
                    if not message.get("more_body", False):
                        validator = validate_command if command else validate_heartbeat if heartbeat else validate_create
                        return validator(json.loads(body.decode("utf-8"), object_pairs_hook=_unique_object))

            data = await asyncio.wait_for(read_body(), 2)
            if data is None:
                return
            if command:
                result = await asyncio.to_thread(self.command, viewer_id, token, data)
                await json_response(send, 200, result, request_id)
            elif heartbeat:
                result = await asyncio.to_thread(self.heartbeat, viewer_id, token, data)
                # The gateway already has the authenticated scoped token. It
                # refreshes its cookie to the returned authoritative expiry;
                # the token itself is never echoed in ViewerState.
                await json_response(send, 200, result, request_id, no_referrer=True)
            else:
                result = await asyncio.to_thread(self.create, data)
                await json_response(send, 201, result, request_id, no_referrer=True)
        except SessionError as exc:
            await json_response(send, exc.status, {"code": exc.code, "detail": exc.detail,
                                "request_id": request_id, "retryable": exc.status in (429, 503),
                                **exc.metadata}, request_id)
        except (ValueError, UnicodeError, RecursionError, asyncio.TimeoutError):
            await error_response(send, 400, "INVALID_REQUEST", "Invalid viewer request.", request_id)
        except Exception:
            await error_response(send, 503, "SERVICE_UNAVAILABLE", "Viewer session unavailable.", request_id, True)


def state_route(scope):
    if scope.get("method") == "GET":
        return _STATE.fullmatch(scope.get("path", ""))


def command_route(scope):
    if scope.get("method") == "POST":
        return _COMMAND.fullmatch(scope.get("path", ""))


def heartbeat_route(scope):
    if scope.get("method") == "POST":
        return _HEARTBEAT.fullmatch(scope.get("path", ""))


def channels_route(scope):
    if scope.get("method") == "GET":
        return _CHANNELS.fullmatch(scope.get("path", ""))


def delete_route(scope):
    if scope.get("method") == "DELETE":
        return _DELETE.fullmatch(scope.get("path", ""))
