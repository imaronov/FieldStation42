"""Live TV's internal playback adapter uses the real SQLite schedule lookup.

No media files, MPV, FFmpeg execution, viewer sessions, or a web server are
needed. The normal project imports still require the ffmpeg-python package.
"""

import datetime
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from fs42.block_plan import BlockPlanEntry
from fs42.live_tv.clock import ServerClock
from fs42.live_tv.playback import ChannelNotFound, ScheduleResolver, UnsupportedScheduleChannel


START = datetime.datetime(2026, 12, 22, 10, 0)
HALF_HOUR = datetime.timedelta(minutes=30)
STATIONS = {
    7: {"network_name": "Toons", "network_type": "standard", "_has_schedule": True,
        "be_right_back_media": "/media/brb.png"},
    8: {"network_name": "Loop", "network_type": "loop", "_has_schedule": True},
    9: {"network_name": "IPTV", "network_type": "streaming", "_has_schedule": False},
    10: {"network_name": "Guide", "network_type": "guide", "_has_schedule": False},
    11: {"network_name": "Web", "network_type": "web", "_has_schedule": False},
    12: {"network_name": "App", "network_type": "executable", "_has_schedule": False},
    13: {"network_name": "Empty", "network_type": "standard", "_has_schedule": True},
}


class ResolverInputTests(unittest.TestCase):
    def test_invalid_channel_or_datetime_is_rejected_before_query(self):
        query = Mock()
        resolver = ScheduleResolver(query=query, stations=Mock())
        for channel, when in [(True, START), ("7", START), (7, None),
                              (7, START.replace(tzinfo=datetime.timezone.utc))]:
            with self.subTest(channel=channel, when=when), self.assertRaises(ValueError):
                resolver.resolve(channel, when)
        query.get_scheduled_play_point.assert_not_called()

    def test_unknown_and_unscheduled_channels_never_query_the_database(self):
        query = Mock()
        resolver = ScheduleResolver(query=query, stations=SimpleNamespace(station_by_channel=STATIONS.get))
        with self.assertRaises(ChannelNotFound):
            resolver.resolve(99, START)
        for channel in (9, 10, 11, 12):
            with self.subTest(channel=channel), self.assertRaises(UnsupportedScheduleChannel):
                resolver.resolve(channel, START)
        query.get_scheduled_play_point.assert_not_called()


class ScheduleResolverTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        conf = {"db_path": str(Path(tmp.name) / "schedule.db"), "normalize_titles": False}
        for target in ("fs42.liquid_io.StationManager", "fs42.catalog_io.StationManager",
                       "fs42.play_point_query.StationManager"):
            patcher = patch(target)
            manager = patcher.start()
            self.addCleanup(patcher.stop)
            manager.return_value.server_conf = conf
            manager.return_value.station_by_name.side_effect = {s["network_name"]: s for s in STATIONS.values()}.get

        from fs42.liquid_io import LiquidIO
        from fs42.liquid_blocks import LiquidBlock, LiquidLoopBlock
        from fs42.play_point_query import PlayPointQuery

        self.io = LiquidIO()
        self.query = PlayPointQuery()
        self.block_class = LiquidBlock
        self.resolver = ScheduleResolver(self.query, SimpleNamespace(station_by_channel=STATIONS.get))
        first = LiquidBlock(SimpleNamespace(dbid=1, title="Cartoons"), START, START + HALF_HOUR, title="Cartoons")
        first.plan = [BlockPlanEntry("/media/pre.mp4", 0, 20, content_type="bump"),
                      BlockPlanEntry("/media/show.mp4", 15, 900),
                      BlockPlanEntry("/media/ad.mp4", 0, 60, content_type="commercial"),
                      BlockPlanEntry("/media/show.mp4", 915, 600)]
        # The next block starts after a gap. Its short plan has an existing BRB fallback.
        second = LiquidBlock(SimpleNamespace(dbid=2, title="Next"), START + 2 * HALF_HOUR, START + 3 * HALF_HOUR, title="Next")
        second.plan = [BlockPlanEntry("/media/next.mp4", 0, 900)]
        self.io.put_liquid_blocks("Toons", [first, second])
        loop = LiquidLoopBlock(SimpleNamespace(dbid=3, title="Looping audio"), START, START + HALF_HOUR, title="Looping audio")
        loop.plan = [BlockPlanEntry("/media/song.mp3", 12, 1800, media_type="audio")]
        self.io.put_liquid_blocks("Loop", [loop])

    def test_media_reference_tracks_actual_sqlite_entry_and_rebuild(self):
        import asyncio
        from fs42.live_tv.app import create_app
        from fs42.live_tv.discovery import EndpointOwner
        from fs42.live_tv.media import ViewerMediaContext

        with tempfile.TemporaryDirectory() as d:
            source = Path(d) / "actual.mp4"
            data = b"actual SQLite planned bytes"
            source.write_bytes(data)
            self.io.delete_liquid_blocks("Toons")
            block = self.block_class(SimpleNamespace(dbid=1, title="Actual"), START,
                                     START + HALF_HOUR, title="Actual")
            block.plan = [BlockPlanEntry(str(source), 0, 10, content_type="bump"),
                          BlockPlanEntry(str(source), 10, 1790)]
            self.io.put_liquid_blocks("Toons", [block])
            start_ns = int(START.replace(tzinfo=datetime.timezone.utc).timestamp()) * 1_000_000_000
            now = Mock(return_value=start_ns)
            clock = ServerClock(now, datetime.timezone.utc)
            resolver = ScheduleResolver(self.query, SimpleNamespace(station_by_channel=STATIONS.get), clock)
            context = ViewerMediaContext("viewer", 7, 1, start_ns // 1000000 + 1800000)

            with EndpointOwner(Path(d) / "runtime") as owner:
                app = create_app(owner, clock, resolver=resolver,
                                 authorize_viewer=lambda viewer, token: context if token == b"valid" else None)
                delivery = app.app.media_delivery
                first = delivery.issue("viewer", b"valid")

                async def request(ref):
                    scope = {"type": "http", "method": "GET",
                             "path": ref.media_url.replace("/live-tv/v1", "/internal/v1"),
                             "client": ("127.0.0.1", 1234), "headers": [
                                 (b"x-fs42-internal-token", owner.endpoint.token.encode()),
                                 (b"x-fs42-actor", b"viewer"), (b"x-fs42-request-id", b"sqlite-media"),
                                 (b"x-fs42-session-token", b"valid"), (b"range", b"bytes=0-5")]}
                    queue = asyncio.Queue()
                    queue.put_nowait({"type": "http.request", "more_body": False, "body": b""})
                    msgs = []
                    async def send(message):
                        msgs.append(message)
                    await app(scope, queue.get, send)
                    return msgs[0]["status"], b"".join(m.get("body", b"") for m in msgs[1:])

                self.assertEqual((206, data[:6]), asyncio.run(request(first)))
                now.return_value = start_ns + 10_000_000_000
                self.assertEqual(409, asyncio.run(request(first))[0])
                second = delivery.issue("viewer", b"valid")
                self.assertNotEqual(first.media_id, second.media_id)
                self.assertEqual((206, data[:6]), asyncio.run(request(second)))
                block.plan[1].skip = 25
                self.io.put_liquid_blocks("Toons", [block])
                self.assertEqual(409, asyncio.run(request(second))[0])
                rebuilt = delivery.issue("viewer", b"valid")
                self.assertNotEqual(second.media_id, rebuilt.media_id)
                self.assertEqual((206, data[:6]), asyncio.run(request(rebuilt)))
                self.io.delete_liquid_blocks("Toons")
                self.assertEqual(503, asyncio.run(request(rebuilt))[0])

    def test_same_persisted_block_and_play_point_one_read(self):
        when = START + datetime.timedelta(seconds=950)
        with patch.object(self.query._io, "get_liquid_block_at", wraps=self.query._io.get_liquid_block_at) as read:
            lookup = self.resolver.resolve(7, when)
        read.assert_called_once_with("Toons", when)
        self.assertEqual((7, "Toons", "standard", when),
                         (lookup.channel_number, lookup.network_name, lookup.network_type, lookup.when))
        self.assertEqual("Cartoons", lookup.block.title)
        self.assertEqual(START, lookup.block.start_time)
        self.assertEqual(START + HALF_HOUR, lookup.block.end_time)
        self.assertIs(lookup.block.plan, lookup.point.plan)
        self.assertIs(lookup.entry, lookup.block.plan[2])
        self.assertEqual("commercial", lookup.entry.content_type)
        self.assertNotIn("/media/", repr(lookup))

    def test_live_viewers_use_current_server_time_and_shared_schedule(self):
        # UTC is a deterministic schedule timezone; production uses host local time.
        start_ns = int(START.replace(tzinfo=datetime.timezone.utc).timestamp()) * 1_000_000_000
        now = Mock(side_effect=[start_ns + 10_123_987_654,
                                start_ns + 10_123_987_654,
                                start_ns + 21_001_000_000,
                                start_ns + 10_123_987_654])
        resolver = ScheduleResolver(self.query, SimpleNamespace(station_by_channel=STATIONS.get),
                                    ServerClock(now, datetime.timezone.utc))
        a = resolver.resolve_now(7)
        b = resolver.resolve_now(7)
        self.assertEqual(a.server_time_ms, b.server_time_ms)
        self.assertEqual(start_ns // 1_000_000 + 10_123, a.server_time_ms)
        self.assertEqual(START + datetime.timedelta(seconds=10, milliseconds=123), a.when)
        self.assertEqual(a.point.index, b.point.index)
        self.assertEqual(a.point.offset, b.point.offset)
        expected = self.query.get_play_point("Toons", a.when)
        self.assertEqual((expected.index, expected.offset), (a.point.index, a.point.offset))
        later = resolver.resolve_now(7)
        self.assertEqual(1, later.point.index)
        self.assertGreater(later.server_time_ms, a.server_time_ms)
        # A backwards OS clock adjustment is authoritative too.
        corrected = resolver.resolve_now(7)
        self.assertEqual(a.server_time_ms, corrected.server_time_ms)
        self.assertEqual(a.point.index, corrected.point.index)
        self.assertEqual(4, now.call_count)
        self.assertIsNone(resolver.resolve(7, START).server_time_ms)

    def _live_at(self, channel, when):
        ns = int(when.replace(tzinfo=datetime.timezone.utc).timestamp() * 1_000_000) * 1000
        resolver = ScheduleResolver(self.query, SimpleNamespace(station_by_channel=STATIONS.get),
                                    ServerClock(lambda: ns, datetime.timezone.utc))
        return resolver.resolve_now(channel)

    def test_live_timing_uses_planned_source_skip_and_boundaries(self):
        epoch = int(START.replace(tzinfo=datetime.timezone.utc).timestamp()) * 1000
        lookup = self._live_at(7, START + datetime.timedelta(seconds=21, milliseconds=123))
        timing = lookup.timing
        self.assertEqual((epoch, epoch + 1800000), (timing.program_start_ms, timing.program_end_ms))
        self.assertEqual((epoch + 20000, epoch + 920000), (timing.entry_start_ms, timing.entry_end_ms))
        self.assertEqual((15000, 1123, 16123), (timing.source_offset_ms, timing.live_offset_ms, timing.source_seek_ms))
        self.assertEqual(timing.entry_end_ms, timing.valid_until_ms)
        self.assertIs(lookup.entry, lookup.block.plan[1])
        boundary = self._live_at(7, START + datetime.timedelta(seconds=920))
        self.assertEqual(0, boundary.timing.live_offset_ms)
        self.assertEqual(epoch + 920000, boundary.timing.entry_start_ms)
        self.assertEqual(2, boundary.point.index)
        loop = self._live_at(8, START + datetime.timedelta(seconds=10))
        self.assertEqual((12000,10000,22000), (loop.timing.source_offset_ms, loop.timing.live_offset_ms,
                                               loop.timing.source_seek_ms))

    def test_live_half_open_block_end_clips_overlong_entry(self):
        self.io.delete_liquid_blocks("Toons")
        block = self.block_class(SimpleNamespace(dbid=1, title="Long"), START,
                                 START + datetime.timedelta(seconds=30), title="Long")
        block.plan = [BlockPlanEntry("/media/long.mp4", 9, 90)]
        self.io.put_liquid_blocks("Toons", [block])
        before = self._live_at(7, START + datetime.timedelta(seconds=29, milliseconds=999))
        self.assertEqual(before.server_time_ms + 1, before.timing.entry_end_ms)
        self.assertEqual(before.timing.program_end_ms, before.timing.valid_until_ms)
        self.assertEqual(39000, before.media.timing.source_end_ms)
        self.assertEqual(1, before.media.timing.remaining_media_ms)
        expired = self._live_at(7, START + datetime.timedelta(seconds=30))
        self.assertIsNone(expired.timing)
        self.assertIsNone(expired.entry)
        self.assertIsNone(expired.media)
        # The exact shared boundary belongs to the adjacent starting block.
        next_block = self.block_class(SimpleNamespace(dbid=2, title="Next"),
                                     block.end_time, block.end_time + datetime.timedelta(seconds=30), title="Next")
        next_block.plan = [BlockPlanEntry("/media/next.mp4", 0, 30)]
        self.io.put_liquid_blocks("Toons", [next_block])
        adjacent = self._live_at(7, block.end_time)
        self.assertEqual("Next", adjacent.block.title)
        self.assertEqual(adjacent.server_time_ms, adjacent.timing.entry_start_ms)
        self.assertEqual(0, adjacent.timing.source_seek_ms)

    def test_live_short_plan_tail_uses_shared_fallback_from_lookup_instant(self):
        when = START + datetime.timedelta(minutes=80)
        result = self._live_at(7, when)
        self.assertIsNot(result.block.plan, result.point.plan)
        self.assertEqual(result.server_time_ms, result.timing.entry_start_ms)
        self.assertEqual(0, result.timing.source_seek_ms)
        self.assertEqual(result.server_time_ms + 600000, result.timing.entry_end_ms)
        gap = self._live_at(7, START + datetime.timedelta(minutes=45))
        self.assertIsNone(gap.timing)
        self.assertIsNone(gap.point)

    def test_generated_reel_sequence_preserved_at_every_boundary(self):
        from fs42.liquid_blocks import ReelBlock
        from fs42.reel_cutter import ReelCutter

        def clip(path, duration, content_type="bump", media_type="video"):
            return SimpleNamespace(path=path, duration=duration,
                                   content_type=content_type, media_type=media_type)

        self.io.delete_liquid_blocks("Toons")
        base = clip("/media/show.mp4", 120, "feature")
        reel = ReelBlock(clip("/media/break-in.mp4", 3),
                         [clip("/media/ad.mp4", 12, "commercial")],
                         clip("/media/break-out.mp4", 2))
        plan = ReelCutter.cut_reels_into_base(
            base, [reel], 10, 80, "center",
            {"path": "/media/open.mp4", "duration": 5},
            {"path": "/media/close.mp4", "duration": 4})
        # Explicitly scheduled intermission metadata is retained as written.
        plan.append(BlockPlanEntry("/media/intermission.mp4", 1, 6,
                                   content_type="intermission", media_type="audio"))
        block = self.block_class(SimpleNamespace(dbid=1, title="Show"), START,
                                 START + datetime.timedelta(seconds=120), title="Show")
        block.plan = plan
        original = [entry.toJSON() for entry in plan]
        self.io.put_liquid_blocks("Toons", [block])
        expected = [
            ("/media/open.mp4", "bump", 0, 5),
            ("/media/show.mp4", "feature", 10, 40),
            ("/media/break-in.mp4", "bump", 0, 3),
            ("/media/ad.mp4", "commercial", 0, 12),
            ("/media/break-out.mp4", "bump", 0, 2),
            ("/media/show.mp4", "feature", 50, 40),
            ("/media/close.mp4", "bump", 0, 4),
            ("/media/intermission.mp4", "intermission", 1, 6),
        ]
        elapsed = 0
        for index, (path, kind, skip, duration) in enumerate(expected):
            for offset in (0, duration / 2, duration - 0.001):
                with self.subTest(index=index, offset=offset):
                    when = START + datetime.timedelta(seconds=elapsed + offset)
                    lookup = self._live_at(7, when)
                    media = lookup.media
                    self.assertEqual((path, kind, index, "Show", False),
                                     (media.path, media.content_type, media.entry_index,
                                      media.program_title, media.is_fallback))
                    self.assertEqual("audio" if kind == "intermission" else "video", media.media_type)
                    self.assertIs(media.timing, lookup.timing)
                    self.assertEqual(skip * 1000 + round(offset * 1000), media.timing.source_seek_ms)
                    self.assertEqual((skip + duration) * 1000, media.timing.source_end_ms)
                    self.assertEqual(round((duration - offset) * 1000), media.timing.remaining_media_ms)
                    self.assertEqual(index, self.query.get_play_point("Toons", lookup.when).index)
                    self.assertNotIn(path, repr(media))
                    self.assertNotIn(path, repr(lookup))
            elapsed += duration
        fallback = self._live_at(7, START + datetime.timedelta(seconds=elapsed))
        self.assertEqual(("/media/brb.png", "bump", True),
                         (fallback.media.path, fallback.media.content_type, fallback.media.is_fallback))
        self.assertEqual((120 - elapsed) * 1000, fallback.media.timing.source_end_ms)
        persisted = self.query.get_programming_block("Toons", START)
        self.assertEqual(original, [entry.toJSON() for entry in persisted.plan])
        self.assertEqual(original, [entry.toJSON() for entry in plan])

    def test_media_descriptor_is_immutable_and_absent_in_gaps(self):
        from dataclasses import FrozenInstanceError

        result = self._live_at(8, START + datetime.timedelta(seconds=1))
        self.assertEqual(("feature", "audio", False), (result.media.content_type,
                         result.media.media_type, result.media.is_stream))
        with self.assertRaises(FrozenInstanceError):
            result.media.content_type = "commercial"
        result.entry.content_type = "changed"
        self.assertEqual("feature", result.media.content_type)
        self.assertIsNone(self._live_at(7, START + datetime.timedelta(minutes=45)).media)
        self.assertIsNone(self.resolver.resolve(7, START).media)

    def test_same_plan_as_physical_lookup(self):
        for second in (10, 21, 921, 1000, 1790):
            when = START + datetime.timedelta(seconds=second)
            expected = self.query.get_play_point("Toons", when)
            actual = self.resolver.resolve(7, when).point
            self.assertEqual((expected.index, expected.offset, expected.block_title),
                             (actual.index, actual.offset, actual.block_title))
            self.assertEqual([entry.toJSON() for entry in expected.plan],
                             [entry.toJSON() for entry in actual.plan])

    def test_loop_block_and_original_audio_plan(self):
        lookup = self.resolver.resolve(8, START + datetime.timedelta(seconds=10))
        self.assertEqual("LiquidLoopBlock", type(lookup.block).__name__)
        self.assertEqual("audio", lookup.entry.media_type)
        self.assertEqual(12, lookup.entry.skip)
        self.assertEqual(1800, lookup.entry.duration)

    def test_persisted_block_and_shared_fallback_not_confused(self):
        lookup = self.resolver.resolve(7, START + datetime.timedelta(minutes=80))
        self.assertEqual("Next", lookup.block.title)
        self.assertEqual("/media/next.mp4", lookup.block.plan[0].path)
        self.assertEqual("/media/brb.png", lookup.entry.path)
        self.assertIsNot(lookup.block.plan, lookup.point.plan)

    def test_gap_and_existing_schedule_exceptions_are_preserved(self):
        from fs42.liquid_manager import ScheduleNotFound
        from fs42.play_point_query import ScheduleBeforeStart, SchedulePastEnd

        gap = self.resolver.resolve(7, START + datetime.timedelta(minutes=45))
        self.assertIsNone(gap.block)
        self.assertIsNone(gap.point)
        self.assertIsNone(gap.entry)
        for channel, when, expected in [(13, START, ScheduleNotFound),
                                        (7, START - datetime.timedelta(seconds=1), ScheduleBeforeStart),
                                        (7, START + 4 * HALF_HOUR, SchedulePastEnd)]:
            with self.assertRaises(expected):
                self.resolver.resolve(channel, when)

    def test_scheduled_off_air_preserves_signoff_pattern_and_return_to_air(self):
        from fs42.liquid_blocks import LiquidOffAirBlock, LiquidWebBlock

        def content(path, duration, dbid):
            return SimpleNamespace(path=path, duration=duration, dbid=dbid,
                                   title=path, content_type="feature", media_type="video")

        signoff = content("/media/signoff.mp4", 5, 31)
        for kind, path in [(LiquidOffAirBlock, "/media/pattern.mp4"),
                           (LiquidWebBlock, ":autobump:=http://internal.invalid/pattern")]:
            with self.subTest(kind=kind.__name__):
                self.io.delete_liquid_blocks("Toons")
                duration = 10 if kind is LiquidOffAirBlock else 25
                pattern = content(path, duration, 32)
                end = START + datetime.timedelta(seconds=30)
                block = kind(pattern, START, end, "Offair", sign_off=signoff)
                block.make_plan(None)
                normal = self.block_class(content("/media/return.mp4", 30, 33),
                                          end, end + HALF_HOUR, title="Offair")
                normal.plan = [BlockPlanEntry("/media/return.mp4", 0, 1800)]
                self.io.put_liquid_blocks("Toons", [block, normal])
                a = self._live_at(7, START + datetime.timedelta(seconds=2))
                self.assertEqual(("off_air", "SCHEDULED_OFF_AIR"), (a.status, a.diagnostic_code))
                self.assertEqual("/media/signoff.mp4", a.media.path)
                self.assertEqual(2000, a.timing.source_seek_ms)
                self.assertEqual(3000, a.timing.remaining_media_ms)
                b = self._live_at(7, START + datetime.timedelta(seconds=6))
                self.assertEqual("off_air", b.status)
                self.assertEqual(path, b.media.path)
                self.assertEqual(1000, b.timing.source_seek_ms)
                self.assertEqual(a.schedule_revision, b.schedule_revision)
                self.assertNotIn(path, repr(b))
                last = self._live_at(7, end - datetime.timedelta(milliseconds=1))
                self.assertEqual("off_air", last.status)
                self.assertEqual(1, last.timing.remaining_media_ms)
                resumed = self._live_at(7, end)
                self.assertEqual("playing", resumed.status)
                self.assertIsNone(resumed.diagnostic_code)
                self.assertEqual("/media/return.mp4", resumed.media.path)
                self.assertEqual(0, resumed.timing.source_seek_ms)

    def test_live_status_mapping_reuses_recovery_and_brb(self):
        build = Mock(return_value=True)
        now = Mock()
        resolver = ScheduleResolver(self.query, SimpleNamespace(station_by_channel=STATIONS.get),
                                    ServerClock(now, datetime.timezone.utc), build)
        for channel, seconds, status, code in [
            (7, -1, "off_air", "SCHEDULE_BEFORE_START"),
            (7, 2700, "off_air", "SCHEDULE_GAP"),
            (13, 0, "building_schedule", "SCHEDULE_MISSING"),
            (7, 5400, "building_schedule", "SCHEDULE_EXPIRED"),
        ]:
            with self.subTest(code=code):
                now.return_value = int((START.replace(tzinfo=datetime.timezone.utc)
                                        + datetime.timedelta(seconds=seconds)).timestamp()) * 1_000_000_000
                r = resolver.resolve_now(channel)
                self.assertEqual((status, code), (r.status, r.diagnostic_code))
                self.assertIsNone(r.media)
                self.assertIsNone(r.timing)
                self.assertEqual(now.return_value // 1_000_000, r.server_time_ms)
        self.assertEqual(["Empty", "Toons"], [call.args[0] for call in build.call_args_list])
        bump = self._live_at(7, START + datetime.timedelta(minutes=80))
        self.assertEqual("playing", bump.status)
        self.assertTrue(bump.media.is_fallback)

    def test_database_failure_returns_safe_state_and_next_lookup_recovers(self):
        import sqlite3
        now = Mock()
        start_ns = int(START.replace(tzinfo=datetime.timezone.utc).timestamp()) * 1_000_000_000
        now.side_effect = [start_ns, start_ns + 1000000000, start_ns + 25000000000]
        build = Mock()
        resolver = ScheduleResolver(self.query, SimpleNamespace(station_by_channel=STATIONS.get),
                                    ServerClock(now, datetime.timezone.utc), build)
        self.assertEqual("playing", resolver.resolve_now(7).status)
        with patch.object(self.query, "get_scheduled_play_point",
                          side_effect=sqlite3.OperationalError("private /media/secret.db")):
            failed = resolver.resolve_now(7)
            self.assertEqual(("technical_difficulty", "SCHEDULE_READ_FAILED"), (failed.status, failed.diagnostic_code))
            self.assertEqual(start_ns // 1000000 + 1000, failed.server_time_ms)
            self.assertIsNone(failed.media)
            self.assertIsNone(failed.entry)
            self.assertIsNone(failed.timing)
            self.assertIsNone(failed.schedule_revision)
            self.assertEqual(1000, failed.retry_after_ms)
            self.assertNotIn("secret.db", repr(failed))
            with self.assertRaises(sqlite3.OperationalError):
                resolver.resolve(7, START)
        restored = resolver.resolve_now(7)
        self.assertEqual("playing", restored.status)
        self.assertEqual(20000, restored.timing.source_seek_ms)
        self.assertEqual(3, now.call_count)
        build.assert_not_called()

    def test_invalid_and_unplayable_plans_distinguished_from_off_air(self):
        from fs42.liquid_blocks import LiquidOffAirBlock
        self.io.delete_liquid_blocks("Loop")
        content = SimpleNamespace(dbid=42, title="Pattern")
        block = self.block_class(content, START, START + HALF_HOUR, title="Broken")
        for plan in [[BlockPlanEntry("/media/secret.mp4", -1, 1800)],
                     [BlockPlanEntry("", 0, 1800)],
                     [BlockPlanEntry("/media/secret.mp4", 0, "bad")]]:
            with self.subTest(plan=plan[0].toJSON()):
                block.plan = plan
                self.io.put_liquid_blocks("Loop", [block])
                failed = self._live_at(8, START)
                self.assertEqual(("technical_difficulty", "INVALID_PLAN"), (failed.status, failed.diagnostic_code))
                self.assertIsNone(failed.media)
                self.assertIsNone(failed.entry)
                self.assertIsNone(failed.schedule_revision)
                self.assertNotIn("secret.mp4", repr(failed))
        block.plan = []
        self.io.put_liquid_blocks("Loop", [block])
        empty = self._live_at(8, START)
        self.assertEqual(("technical_difficulty", "NO_PLAYABLE_ENTRY"), (empty.status, empty.diagnostic_code))
        offair = LiquidOffAirBlock(content, START, START + HALF_HOUR, "Offair")
        offair.plan = []
        self.io.put_liquid_blocks("Loop", [offair])
        intentional = self._live_at(8, START)
        self.assertEqual("off_air", intentional.status)
        self.assertIsNone(intentional.media)
        block.plan = [BlockPlanEntry("/media/tiny.mp4", 0, 0.0004),
                      BlockPlanEntry("/media/after.mp4", 0, 1799)]
        self.io.put_liquid_blocks("Loop", [block])
        tiny = self._live_at(8, START)
        self.assertEqual(("tuning", "ENTRY_BOUNDARY"), (tiny.status, tiny.diagnostic_code))
        self.assertIsNone(tiny.media)
        self.assertEqual(1, tiny.retry_after_ms)
        self.assertEqual("playing", self._live_at(8, START + datetime.timedelta(milliseconds=1)).status)

    def test_live_missing_expired_future_gap_and_recovery(self):
        build = Mock(return_value=True)
        now = Mock()
        resolver = ScheduleResolver(self.query, SimpleNamespace(station_by_channel=STATIONS.get),
                                    ServerClock(now, datetime.timezone.utc), build)

        def lookup(channel, when):
            now.return_value = int(when.replace(tzinfo=datetime.timezone.utc).timestamp()) * 1_000_000_000
            result = resolver.resolve_now(channel)
            self.assertEqual(when, result.when)
            self.assertEqual(now.return_value // 1_000_000, result.server_time_ms)
            self.assertIsNone(result.media)
            self.assertIsNone(result.timing)
            self.assertIsNone(result.entry)
            self.assertIsNone(result.schedule_revision)
            self.assertEqual(1000, result.retry_after_ms)
            return result

        for channel, when, state, requested in [
            (13, START, "missing", True),
            (7, START - datetime.timedelta(seconds=1), "before_start", False),
            (7, START + HALF_HOUR, "gap", False),
            (7, START + datetime.timedelta(minutes=45), "gap", False),
            (7, START + 3 * HALF_HOUR, "expired", True),
            (7, START + 4 * HALF_HOUR, "expired", True),
        ]:
            with self.subTest(state=state, when=when):
                result = lookup(channel, when)
                self.assertEqual((state, requested), (result.schedule_state, result.build_requested))
        self.assertEqual(["Empty", "Toons", "Toons"], [c.args[0] for c in build.call_args_list])
        self.assertEqual(6, now.call_count)
        build.return_value = False
        self.assertFalse(lookup(13, START).build_requested)
        self.assertEqual("missing", self._live_at(13, START).schedule_state)
        with self.assertRaises(ChannelNotFound):
            resolver.resolve_now(999)
        with self.assertRaises(UnsupportedScheduleChannel):
            resolver.resolve_now(9)
        self.assertEqual(4, build.call_count)

    def test_live_rebuilt_schedule_uses_fresh_revision_and_current_seek(self):
        now = Mock()
        build = Mock(return_value=True)
        start_ns = int(START.replace(tzinfo=datetime.timezone.utc).timestamp()) * 1_000_000_000
        now.return_value = start_ns + 25_000_000_000
        resolver = ScheduleResolver(self.query, SimpleNamespace(station_by_channel=STATIONS.get),
                                    ServerClock(now, datetime.timezone.utc), build)
        old = resolver.resolve_now(7)
        self.assertEqual("ready", old.schedule_state)
        self.assertEqual(20_000, old.timing.source_seek_ms)
        self.assertEqual(old.schedule_revision, resolver.resolve_now(7).schedule_revision)
        self.assertEqual(old.schedule_revision, self._live_at(7, START).schedule_revision)
        self.assertNotIn("/media/", old.schedule_revision)
        self.io.delete_liquid_blocks("Toons")
        missing = resolver.resolve_now(7)
        self.assertEqual("missing", missing.schedule_state)
        self.assertIsNone(missing.schedule_revision)
        self.assertIsNone(missing.media)
        build.assert_called_once_with("Toons")
        block = self.block_class(SimpleNamespace(dbid=1, title="Cartoons"), START, START + HALF_HOUR, title="Cartoons")
        block.plan = [BlockPlanEntry("/media/new.mp4", 12, 1800)]
        self.io.put_liquid_blocks("Toons", [block])
        now.return_value = start_ns + 40_000_000_000
        rebuilt = resolver.resolve_now(7)
        self.assertEqual("ready", rebuilt.schedule_state)
        self.assertEqual(52000, rebuilt.timing.source_seek_ms)
        self.assertEqual("/media/new.mp4", rebuilt.media.path)
        self.assertNotEqual(old.schedule_revision, rebuilt.schedule_revision)
        self.assertEqual("/media/show.mp4", old.media.path)
        self.assertEqual(rebuilt.schedule_revision, resolver.resolve_now(7).schedule_revision)
        # A silent in-place plan change without deleting the row also changes
        # the revision, even with the same title, path and scheduled bounds.
        block.plan[0].skip = 25
        self.io.put_liquid_blocks("Toons", [block])
        changed = resolver.resolve_now(7)
        self.assertNotEqual(rebuilt.schedule_revision, changed.schedule_revision)
        self.assertEqual(65000, changed.timing.source_seek_ms)
        self.assertEqual(1, build.call_count)

    def test_query_reads_latest_data_without_schedule_cache(self):
        previous = self.resolver.resolve(7, START)
        self.io.delete_liquid_blocks("Toons")
        replacement = self.block_class(SimpleNamespace(dbid=4, title="Replacement"), START, START + HALF_HOUR, title="Replacement")
        replacement.plan = [BlockPlanEntry("/media/replacement.mp4", 0, 1800)]
        self.io.put_liquid_blocks("Toons", [replacement])
        latest = self.resolver.resolve(7, START)
        self.assertEqual("Replacement", latest.block.title)
        self.assertEqual("Cartoons", previous.block.title)
        self.assertIsNot(previous.block, latest.block)


if __name__ == "__main__":
    unittest.main()
