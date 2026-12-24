"""Internal Live TV adapter for the existing persisted schedule and plan.

This module uses the authoritative server clock for live lookup and timing.
It does not authorize tuning or serve media. Its result contains private
source references and must never be serialized directly to a browser.
"""

from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
import hashlib
import hmac
import json
import secrets
import sqlite3
import threading
from typing import TYPE_CHECKING, Callable

from .clock import ServerClock
from .timeline import PlaybackTiming, TimelineError, resolve_timing, _program_window

if TYPE_CHECKING:
    from fs42.block_plan import BlockPlanEntry
    from fs42.liquid_blocks import LiquidBlock
    from fs42.liquid_manager import PlayPoint
    from fs42.play_point_query import PlayPointQuery
    from fs42.station_manager import StationManager


# Process-local opaque revision; source paths never appear in the identifier.
_REVISION_KEY = secrets.token_bytes(32)
SCHEDULE_RETRY_MS = 1000
GUIDE_HOURS = 3
GUIDE_LIMIT = 12


def program_title(title):
    return title[:256] if isinstance(title, str) and title.strip() else "Untitled program"


def _schedule_revision(station, block):
    payload = json.dumps([
        station["network_name"], station["network_type"], type(block).__name__,
        block.start_time.isoformat(), block.end_time.isoformat(), block.title,
        station.get("be_right_back_media"), [entry.toJSON() for entry in block.plan],
    ], sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hmac.new(_REVISION_KEY, payload, hashlib.sha256).hexdigest()


class ChannelNotFound(LookupError):
    """No configured station for the requested channel."""


class UnsupportedScheduleChannel(ValueError):
    """This channel does not use the scheduled Liquid playback path."""


@dataclass(frozen=True)
class ScheduledLookup:
    """One request-local block and selected play point, not a browser plan.

    The LiquidBlock and PlayPoint are the original rehydrated objects from the
    shared query, not a second scheduler or a session cache. Treat them as
    read-only. The effective plan can differ from the persisted block plan
    (for example the existing be-right-back fallback).
    """

    channel_number: int
    network_name: str
    network_type: str
    when: datetime
    block: "LiquidBlock | None" = field(repr=False)
    point: "PlayPoint | None" = field(repr=False)
    server_time_ms: int | None = None
    timing: PlaybackTiming | None = None
    media: "ScheduledMedia | None" = field(default=None, repr=False)
    schedule_state: str | None = None
    schedule_revision: str | None = None
    build_requested: bool = False
    retry_after_ms: int | None = None
    # Safe contract status and diagnostic code (never source paths/messages).
    status: str | None = None
    diagnostic_code: str | None = None

    @property
    def entry(self) -> "BlockPlanEntry | None":
        """The exact entry selected by the shared PlayPoint algorithm."""
        if self.point is None:
            return None
        return self.point.plan[self.point.index]


@dataclass(frozen=True)
class ScheduledMedia:
    """Private, immutable playback intent for one selected Liquid entry.

    A repeated path is not a repeated entry: preserve its plan index and
    original clip offsets. Authorization, source validation and actual
    playback are deliberately not performed here.
    """

    path: str = field(repr=False)
    entry_index: int
    content_type: str
    media_type: str
    is_stream: bool
    program_title: str
    is_fallback: bool
    timing: PlaybackTiming

    @classmethod
    def from_lookup(cls, lookup: ScheduledLookup, timing: PlaybackTiming):
        entry, point = lookup.entry, lookup.point
        return cls(entry.path, point.index, entry.content_type, entry.media_type,
                   entry.is_stream, lookup.block.title,
                   point.plan is not lookup.block.plan, timing)


class ScheduleResolver:
    """Resolve configured standard/loop channels using PlayPointQuery.

    Station lookup and querying are injectable for isolated tests. Production
    uses the existing StationManager and SQLite-backed query, initialized only
    when the resolver is used. No schedule or play point is cached here.
    """

    def __init__(self, query: "PlayPointQuery | None" = None,
                 stations: "StationManager | None" = None,
                 clock: ServerClock | None = None,
                 request_build: Callable[[str], bool] | None = None):
        self._query = query
        self._stations = stations
        self._clock = clock if clock is not None else ServerClock()
        self._request_build = request_build
        self._init_lock = threading.Lock()

    def _station_manager(self):
        # StationManager is a lazily initialized shared configuration object.
        # A second worker must not observe its partially populated indexes.
        if self._stations is None:
            with self._init_lock:
                if self._stations is None:
                    from fs42.station_manager import StationManager
                    self._stations = StationManager()
        return self._stations

    def _play_query(self):
        # LiquidIO opens a new SQLite connection per operation; serialize
        # first-use schema setup, not independent channel lookups.
        if self._query is None:
            with self._init_lock:
                if self._query is None:
                    from fs42.play_point_query import PlayPointQuery
                    self._query = PlayPointQuery()
        return self._query

    def resolve_now(self, channel_number: int) -> ScheduledLookup:
        """Resolve live programming from one fresh server-clock sample.

        No browser time is accepted. Keep the epoch timestamp used for the
        lookup so future state responses can describe that same instant.
        """
        reading = self._clock.now()
        station = self._station(channel_number, reading.schedule_time)
        # Keep channel/input errors and explicit-time lookup behavior intact.
        # Only live schedule I/O and plan resolution are translated to a
        # temporary safe state. Never return exception text or an old plan.
        try:
            return self._resolve_live(channel_number, station, reading)
        except (sqlite3.Error, OSError):
            return self._technical(channel_number, station, reading, "SCHEDULE_READ_FAILED")
        except (TimelineError, ValueError, TypeError, KeyError, IndexError,
                AttributeError, OverflowError):
            return self._technical(channel_number, station, reading, "INVALID_PLAN")
        except RuntimeError:
            return self._technical(channel_number, station, reading, "SCHEDULE_RESOLUTION_FAILED")

    def _resolve_live(self, channel_number, station, reading):
        from fs42.liquid_blocks import LiquidOffAirBlock, LiquidWebBlock
        from fs42.liquid_manager import ScheduleNotFound
        from fs42.play_point_query import ScheduleBeforeStart, SchedulePastEnd

        try:
            lookup = self._lookup(channel_number, reading.schedule_time, station)
        except (ScheduleNotFound, ScheduleBeforeStart, SchedulePastEnd) as exc:
            state = ("missing" if isinstance(exc, ScheduleNotFound) else
                     "expired" if isinstance(exc, SchedulePastEnd) else "before_start")
            return self._unavailable(channel_number, station, reading, state)
        if lookup.block is None:
            return self._unavailable(channel_number, station, reading, "gap")
        if reading.schedule_time >= lookup.block.end_time:
            # The physical query includes the end instant. Distinguish a
            # terminal expired schedule from a hole between existing blocks.
            _, end = self._query.get_extents(station["network_name"])
            state = "expired" if end is not None and end <= reading.schedule_time else (
                "missing" if end is None else "gap")
            return self._unavailable(channel_number, station, reading, state)
        # The scheduler uses a LiquidWebBlock with the exact title "Offair"
        # for generated off-air autobumps (including optional sign-off).
        # Do not infer off-air from ordinary program titles or filenames.
        off_air = (isinstance(lookup.block, LiquidOffAirBlock) or
                   (isinstance(lookup.block, LiquidWebBlock) and lookup.block.title == "Offair"))
        timing = resolve_timing(lookup, reading, self._clock)
        if lookup.entry is not None and (not isinstance(lookup.entry.path, str)
                                          or not lookup.entry.path.strip()):
            raise TimelineError("Missing planned media reference.")
        # The shared physical query uses inclusive block ends. Do not expose
        # a stale entry to Live TV when no half-open timing window remains.
        # Snapshot exactly the selected entry, never filter commercials,
        # merge clips sharing a path, or substitute a different title/media.
        # A fractional tail shorter than one representable source millisecond
        # has no playable media; the timing still tells callers when to replan.
        media = (ScheduledMedia.from_lookup(lookup, timing)
                 if timing is not None and timing.remaining_media_ms > 0 else None)
        if off_air:
            status, reason = "off_air", "SCHEDULED_OFF_AIR"
        elif media is not None:
            status, reason = "playing", None
        elif timing is not None:
            # A rounding-only sub-ms tail is a normal transition, not a fault.
            status, reason = "tuning", "ENTRY_BOUNDARY"
        else:
            status, reason = "technical_difficulty", "NO_PLAYABLE_ENTRY"
        return replace(lookup, server_time_ms=reading.server_time_ms,
                       point=lookup.point if timing is not None else None,
                       timing=timing, media=media,
                       schedule_state="ready" if media is not None else "unplayable",
                       schedule_revision=_schedule_revision(station, lookup.block),
                       status=status, diagnostic_code=reason,
                       retry_after_ms=(None if media is not None else
                                       max(1, min(SCHEDULE_RETRY_MS, timing.valid_until_ms - reading.server_time_ms))
                                       if timing is not None else SCHEDULE_RETRY_MS))

    def _unavailable(self, channel_number, station, reading, state):
        requested = False
        building = state in {"missing", "expired"}
        if building and self._request_build is not None:
            requested = bool(self._request_build(station["network_name"]))
        # Queued, throttled and in-flight requests all use the same recovery
        # state; build_requested alone indicates a new accepted submission.
        return ScheduledLookup(channel_number, station["network_name"],
                               station["network_type"], reading.schedule_time,
                               None, None, server_time_ms=reading.server_time_ms,
                               schedule_state=state, build_requested=requested,
                               retry_after_ms=SCHEDULE_RETRY_MS,
                               status="building_schedule" if building else "off_air",
                               diagnostic_code={"missing": "SCHEDULE_MISSING",
                                                "expired": "SCHEDULE_EXPIRED",
                                                "before_start": "SCHEDULE_BEFORE_START",
                                                "gap": "SCHEDULE_GAP"}[state])

    def _technical(self, channel_number, station, reading, reason):
        return ScheduledLookup(channel_number, station["network_name"],
                               station["network_type"], reading.schedule_time,
                               None, None, server_time_ms=reading.server_time_ms,
                               schedule_state="error", status="technical_difficulty",
                               diagnostic_code=reason, retry_after_ms=SCHEDULE_RETRY_MS)

    def resolve(self, channel_number: int, when: datetime) -> ScheduledLookup:
        return self._lookup(channel_number, when, self._station(channel_number, when))

    def viewer_channel_locked(self, channel_number: int) -> bool:
        """Check the configured station and existing parental policy before media lookup."""
        station = self._station(channel_number, self._clock.now().schedule_time)
        pin = str(self._station_manager().server_conf.get("parental_controls_pin", ""))
        return bool(len(pin) == 4 and pin.isdigit() and
                    (station.get("parental_controls") or
                     station.get("station_conf", {}).get("parental_controls")))

    def viewer_channels(self):
        """Visible, supported channel numbers for viewer channel up/down only."""
        return sorted({station["channel_number"] for station in self._station_manager().stations
                       if type(station.get("channel_number")) is int
                       and station.get("network_type") in {"standard", "loop"}
                       and station.get("_has_schedule", True)
                       and not (station.get("hidden") or station.get("station_conf", {}).get("hidden"))})

    def viewer_channel_list(self):
        """Safe browser projection of the same visible tuning policy."""
        result = []
        for number in self.viewer_channels():
            try:
                station = self._station(number, self._clock.now().schedule_time)
                locked = self.viewer_channel_locked(number)
            except (ChannelNotFound, UnsupportedScheduleChannel):
                continue
            name = station["network_name"]
            result.append({"channel_number": number, "network_name": name,
                           "display_name": station.get("network_long_name") or name,
                           "network_type": station["network_type"], "media_type": "video",
                           "hidden": False, "locked": locked, "has_schedule": True,
                           "availability": "locked" if locked else "available"})
        return result

    def viewer_program_guide(self, channels, reading):
        """Read only visible, unlocked stations. Never resolve media or build schedules."""
        result = []
        start = reading.schedule_time
        end = start + timedelta(hours=GUIDE_HOURS)
        for channel in channels:
            row = {"channel_number": channel["channel_number"], "current": None,
                   "upcoming": [], "status": "locked" if channel["locked"] else "unavailable"}
            if not channel["locked"]:
                try:
                    records = self._play_query().get_program_metadata(
                        channel["network_name"], start, end, GUIDE_LIMIT)
                    for title, kind, raw_start, raw_end in records:
                        left, right = datetime.fromisoformat(raw_start), datetime.fromisoformat(raw_end)
                        if not left < right or right <= start or left >= end:
                            continue
                        off_air = kind == "LiquidOffAirBlock" or (kind == "LiquidWebBlock" and title == "Offair")
                        program = {"title": "Off air" if off_air else program_title(title),
                                   "start_local": left.isoformat(timespec="minutes"),
                                   "end_local": right.isoformat(timespec="minutes")}
                        if left <= start < right:
                            first, last = _program_window(self._clock, reading, left, right)
                            row["current"] = dict(program, program_start_ms=first, program_end_ms=last)
                        elif start < left:
                            row["upcoming"].append(program)
                    row["status"] = "available" if row["current"] or row["upcoming"] else "unavailable"
                except Exception:
                    # Discovery must still work when the optional metadata reader
                    # cannot initialize, or a persisted row is malformed.
                    row.update(current=None, upcoming=[], status="unavailable")
            result.append(row)
        return result

    def _station(self, channel_number: int, when: datetime):
        # Explicit-time lookup is for internal queries and tests only. Live
        # requests must use resolve_now; silently stripping a timezone here
        # would select the wrong locally scheduled media.
        if type(channel_number) is not int:
            raise ValueError("Channel number must be an integer.")
        if not isinstance(when, datetime) or when.tzinfo is not None:
            raise ValueError("Schedule lookup requires a naive server-local datetime.")

        station = self._station_manager().station_by_channel(channel_number)
        if station is None:
            raise ChannelNotFound("Unknown configured channel.")
        network_type = station["network_type"]
        if network_type not in {"standard", "loop"} or not station.get("_has_schedule", True):
            raise UnsupportedScheduleChannel("Channel requires a different playback resolver.")

        return station

    def _lookup(self, channel_number, when, station):
        # Both objects are from the same block read, even if a schedule is
        # concurrently rebuilt. Preserve existing ScheduleNotFound,
        # ScheduleBeforeStart and SchedulePastEnd for explicit-time queries.
        block, point = self._play_query().get_scheduled_play_point(station["network_name"], when, station)
        return ScheduledLookup(channel_number, station["network_name"], station["network_type"], when, block, point)
