"""Concurrent channels retain independent leases, schedules and authorization."""

from concurrent.futures import ThreadPoolExecutor
import asyncio
import datetime
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from fs42.live_tv.clock import ServerClock
from fs42.live_tv.playback import ScheduleResolver
from fs42.live_tv.sessions import SessionError, ViewerRegistry
from test import test_live_tv_playback as schedule_fixture

START, STATIONS = schedule_fixture.START, schedule_fixture.STATIONS


class ConcurrentViewerTests(unittest.TestCase):
    def test_slow_channel_does_not_block_other_viewer_or_revive_expired_lease(self):
        now = [1760000000000]
        entered, release = threading.Event(), threading.Event()
        stall = [False]

        def policy(channel):
            if channel == 7 and stall[0]:
                entered.set()
                if not release.wait(5):
                    raise AssertionError("Other channel did not progress")
            return False

        registry = ViewerRegistry(ServerClock(lambda: now[0] * 1000000),
                                  SimpleNamespace(viewer_channel_locked=policy), "instance",
                                  max_viewers=2, session_timeout_seconds=30)
        a = registry.create({"channel_number": 7})
        b = registry.create({"channel_number": 8})
        aid, at = a["viewer_id"], a["credential"]["token"].encode()
        bid, bt = b["viewer_id"], b["credential"]["token"].encode()
        stall[0] = True
        with ThreadPoolExecutor(max_workers=2) as pool:
            pending = pool.submit(registry.heartbeat, aid, at, {})
            try:
                self.assertTrue(entered.wait(2))
                now[0] += 20000
                renewed = pool.submit(registry.heartbeat, bid, bt, {}).result(2)
                self.assertEqual(8, renewed["channel_number"])
                self.assertEqual(8, pool.submit(registry.authorize_media, bid, bt).result(2).channel_number)
                self.assertIsNone(registry.authorize_media(bid, at))
                now[0] += 11000
                self.assertEqual(1, pool.submit(registry.reap_expired).result(2))
            finally:
                release.set()
            with self.assertRaises(SessionError):
                pending.result(2)
        self.assertIsNone(registry.authorize_media(aid, at))
        self.assertEqual(8, registry.authorize_media(bid, bt).channel_number)

    def test_cold_resolver_initializes_once_without_serializing_queries(self):
        barrier = threading.Barrier(2, timeout=4)
        query = Mock()
        def lookup(*args):
            barrier.wait()
            return None, None
        query.get_scheduled_play_point.side_effect = lookup
        stations = SimpleNamespace(station_by_channel=STATIONS.get)
        with patch("fs42.station_manager.StationManager", return_value=stations) as manager, \
                patch("fs42.play_point_query.PlayPointQuery", return_value=query) as factory:
            resolver = ScheduleResolver()
            with ThreadPoolExecutor(max_workers=2) as pool:
                futures = [pool.submit(resolver.resolve, number, START) for number in (7, 8)]
                self.assertEqual([7, 8], [f.result(5).channel_number for f in futures])
            manager.assert_called_once_with()
            factory.assert_called_once_with()


class ConcurrentScheduleTests(unittest.TestCase):
    # Use the established real SQLite fixture, not a shared mock playback cursor.
    setUp = schedule_fixture.ScheduleResolverTests.setUp

    def test_two_channels_resolve_independent_media_at_same_server_time(self):
        barrier = threading.Barrier(2, timeout=4)
        lookup = self.query.get_scheduled_play_point
        def concurrent_lookup(*args, **kwargs):
            barrier.wait()
            return lookup(*args, **kwargs)
        when = START + datetime.timedelta(seconds=30)
        epoch_ns = int(when.replace(tzinfo=datetime.timezone.utc).timestamp()) * 1000000000
        self.resolver = ScheduleResolver(self.query, SimpleNamespace(station_by_channel=STATIONS.get),
                                         ServerClock(lambda: epoch_ns, datetime.timezone.utc))
        with patch.object(self.query, "get_scheduled_play_point", side_effect=concurrent_lookup):
            with ThreadPoolExecutor(max_workers=2) as pool:
                a, b = [pool.submit(self.resolver.resolve_now, n) for n in (7, 8)]
                one, two = a.result(5), b.result(5)
        self.assertEqual((7, 8), (one.channel_number, two.channel_number))
        self.assertEqual("/media/show.mp4", one.media.path)
        self.assertEqual("/media/song.mp3", two.media.path)
        self.assertNotEqual(one.schedule_revision, two.schedule_revision)
        self.assertEqual(one.server_time_ms, two.server_time_ms)

    def test_concurrent_authorized_delivery_and_recovery_of_distinct_channels(self):
        from fs42.block_plan import BlockPlanEntry
        from fs42.live_tv.app import create_app
        from fs42.live_tv.discovery import Endpoint
        from fs42.live_tv.media import MediaError
        from fs42.live_tv.hls import HLSReference

        with tempfile.TemporaryDirectory() as directory:
            for name, payload in (("Toons", b"channel-seven"), ("Loop", b"channel-eight")):
                source = Path(directory) / (name + ".mp4")
                source.write_bytes(payload)
                self.io.delete_liquid_blocks(name)
                block = self.block_class(SimpleNamespace(dbid=1, title=name), START,
                                         START + datetime.timedelta(seconds=90), title=name)
                block.plan = [BlockPlanEntry(str(source), 0, 90)]
                self.io.put_liquid_blocks(name, [block])
            when = START + datetime.timedelta(seconds=10)
            epoch_ns = int(when.replace(tzinfo=datetime.timezone.utc).timestamp()) * 1000000000
            clock = ServerClock(lambda: epoch_ns, datetime.timezone.utc)
            resolver = ScheduleResolver(self.query, SimpleNamespace(station_by_channel=STATIONS.get,
                                                                     server_conf={}), clock)
            owner = SimpleNamespace(endpoint=Endpoint.new(4243))
            app = create_app(owner, clock, resolver=resolver, max_viewers=2)
            registry, delivery = app.app.viewer_registry, app.app.media_delivery
            a, b = [registry.create({"channel_number": n}) for n in (7, 8)]
            aid, at = a["viewer_id"], a["credential"]["token"].encode()
            bid, bt = b["viewer_id"], b["credential"]["token"].encode()

            # Isolate preparation from platform-specific file descriptor
            # identity and encoders; exercise real recovery permits, scoped
            # media selection, server timing and pre/post-preparation checks.
            barrier = threading.Barrier(2, timeout=5)
            def prepare(viewer, token, media_id, *, guard):
                selected = delivery._checked(viewer, token, media_id)
                barrier.wait()
                guard()
                start, anchor = delivery._source_window(selected)
                return HLSReference(media_id, selected.ref.media_url, selected.ref.valid_until_ms,
                                    start, start + 90000, anchor, 0)
            with patch.object(delivery, "prepare_hls", side_effect=prepare):
                with ThreadPoolExecutor(max_workers=2) as pool:
                    futures = [pool.submit(delivery.recover, v, t, 0, "retry", "hls")
                               for v, t in ((aid, at), (bid, bt))]
                    first, second = [f.result(8) for f in futures]
            self.assertEqual(["playing", "playing"], [first["status"], second["status"]])
            self.assertEqual(first["server_time_ms"], second["server_time_ms"])
            self.assertNotEqual(first["plan"], second["plan"])
            self.assertEqual(first["plan"]["seek_ms"], second["plan"]["seek_ms"])
            ar, br = delivery.issue(aid, at), delivery.issue(bid, bt)

            async def request(ref, token):
                scope = {"type": "http", "method": "GET",
                         "path": ref.media_url.replace("/live-tv/v1", "/internal/v1"),
                         "client": ("127.0.0.1", 1234), "headers": [
                             (b"x-fs42-internal-token", owner.endpoint.token.encode()),
                             (b"x-fs42-actor", b"viewer"), (b"x-fs42-request-id", b"concurrent"),
                             (b"x-fs42-session-token", token), (b"range", b"bytes=8-12")]}
                queue = asyncio.Queue()
                queue.put_nowait({"type": "http.request", "more_body": False, "body": b""})
                messages = []
                async def send(message):
                    messages.append(message)
                await app(scope, queue.get, send)
                return messages[0]["status"], b"".join(m.get("body", b"") for m in messages[1:])

            # The two authorized media IDs select different real source files.
            with ThreadPoolExecutor(max_workers=2) as pool:
                one = pool.submit(delivery._checked, aid, at, ar.media_id)
                two = pool.submit(delivery._checked, bid, bt, br.media_id)
                self.assertEqual(b"channel-seven", one.result(5).path.read_bytes())
                self.assertEqual(b"channel-eight", two.result(5).path.read_bytes())
            self.assertEqual(401, asyncio.run(request(ar, bt))[0])
            registry.command(aid, at, {"command_id": "retune-a", "expected_playback_revision": 0,
                                       "action": "tune", "args": {"channel_number": 8}})
            self.assertEqual(409, asyncio.run(request(ar, at))[0])
            self.assertEqual(br, delivery.issue(bid, bt))
            self.assertEqual(0, registry.state(bid, bt)["playback_revision"])
            with self.assertRaises(MediaError):
                delivery.recover(aid, at, 0, "retry", "hls")
