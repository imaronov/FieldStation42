"""Shared bytes never confer another viewer's playback authorization."""

from concurrent.futures import ThreadPoolExecutor
import asyncio
from dataclasses import replace
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from fs42.live_tv.hls import HLSStore
from fs42.live_tv.quality import QualityProfile
from fs42.live_tv.rendition import (DeliveryChoice, DeliveryReference, PreparedRendition,
                                     RenditionError, RenditionStore, rendition_key)
from fs42.live_tv.media import MediaError
from test import test_live_tv_sessions as session_fixture
from test.test_live_tv_rendition import mp4_data
from test.test_live_tv_hls import plan_fixture, ts_data


class SharingTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "source.mkv"
        self.path.write_bytes(b"source")
        self.choice = DeliveryChoice("transcode", "video/mp4", 0, 1, 1000, 7000)

    def binding(self, media_id, data, expires=100):
        ref = DeliveryReference(media_id, "/media/" + media_id, expires, "transcode",
                                "video/mp4", 1000, 7000, 0, 0)
        return PreparedRendition("source-" + media_id, ref, data)

    def test_compatibility_key_uses_only_byte_affecting_inputs(self):
        choice = self.choice
        key = rendition_key(self.path, (1,), choice)
        self.assertEqual(key, rendition_key(self.path, (1,), replace(choice, subtitle_index=3)))
        for changed in (replace(choice, mode="remux"), replace(choice, mime="audio/mp4"),
                        replace(choice, source_start_ms=1001), replace(choice, source_end_ms=7001),
                        replace(choice, audio_index=2), replace(choice, video_index=None),
                        replace(choice, quality=QualityProfile("480p", 854, 480, 1200, 128)),
                        replace(choice, quality=replace(choice.quality, audio_kbps=64))):
            self.assertNotEqual(key, rendition_key(self.path, (1,), changed))
        self.assertNotEqual(key, rendition_key(self.path, (2,), choice))
        self.assertNotEqual(key, rendition_key(self.path.with_suffix(".mp4"), (1,), choice))

    def test_sequential_reuse_private_bindings_expiry_and_incompatible_render(self):
        runner = Mock(side_effect=[mp4_data(b"first"), mp4_data(b"second"), mp4_data(b"third")])
        store = RenditionStore(runner=runner)
        with self.path.open("rb") as handle:
            a = store.produce(self.path, handle, self.choice, Mock())
            b = store.produce(self.path, handle, replace(self.choice, subtitle_index=3), Mock())
            self.assertIs(a, b)
            self.assertEqual(1, runner.call_count)
            store.put("viewer-A", self.binding("a", a, 20), 0)
            store.put("viewer-B", self.binding("b", b), 0)
            self.assertEqual(len(a), store._bytes)
            self.assertIsNone(store.get("viewer-B", "a", 0))
            self.assertIsNone(store.get("viewer-A", "a", 20))
            self.assertIs(b, store.get("viewer-B", "b", 20).data)
            with self.assertRaisesRegex(RuntimeError, "revoked"):
                store.produce(self.path, handle, self.choice, Mock(side_effect=RuntimeError("revoked")))
            c = store.produce(self.path, handle, replace(self.choice, audio_index=2), Mock())
            self.assertNotEqual(a, c)
            self.assertEqual(2, runner.call_count)
        self.path.write_bytes(b"new source bytes")
        with self.path.open("rb") as handle:
            d = store.produce(self.path, handle, self.choice, Mock())
        self.assertNotEqual(a, d)
        self.assertEqual(3, runner.call_count)

    def test_byte_eviction_drops_all_old_bindings_without_rebinding_urls(self):
        first, second = mp4_data(b"one"), mp4_data(b"two")
        store = RenditionStore(max_bytes=len(first), runner=Mock(side_effect=[first, second]))
        with self.path.open("rb") as handle:
            data = store.produce(self.path, handle, self.choice, Mock())
            store.put("a", self.binding("one", data), 0)
            store.put("b", self.binding("two", data), 0)
            self.assertEqual(len(first), store._bytes)
            store.produce(self.path, handle, replace(self.choice, source_end_ms=8000), Mock())
        self.assertIsNone(store.get("a", "one", 0))
        self.assertIsNone(store.get("b", "two", 0))
        self.assertEqual(len(second), store._bytes)

    def test_concurrent_compatible_renders_coalesce_and_waiter_checks_own_lease(self):
        entered, release, waiting = threading.Event(), threading.Event(), threading.Event()
        def render(*args):
            entered.set()
            self.assertTrue(release.wait(5))
            return mp4_data()
        store = RenditionStore(runner=Mock(side_effect=render))
        waiter_checks = 0
        def check_waiter():
            nonlocal waiter_checks
            waiter_checks += 1
            if waiter_checks >= 2:
                waiting.set()
        with self.path.open("rb") as a, self.path.open("rb") as b, ThreadPoolExecutor(2) as pool:
            owner = pool.submit(store.produce, self.path, a, self.choice, Mock())
            try:
                self.assertTrue(entered.wait(3))
                waiter = pool.submit(store.produce, self.path, b, self.choice, check_waiter)
                self.assertTrue(waiting.wait(3))
            finally:
                release.set()
            self.assertIs(owner.result(5), waiter.result(5))
        self.assertEqual(1, store.runner.call_count)
        self.assertGreaterEqual(waiter_checks, 3)

    def test_revoked_progressive_or_hls_owner_does_not_publish_or_disclose_failure(self):
        for hls in (False, True):
            with self.subTest(hls=hls):
                entered, release, waiting = threading.Event(), threading.Event(), threading.Event()
                revoked = threading.Event()
                def owner_check():
                    if revoked.is_set():
                        raise RuntimeError("private owner authorization failure")
                def render(*args):
                    entered.set()
                    self.assertTrue(release.wait(5))
                    return ts_data() if hls else mp4_data()
                store = HLSStore(runner=Mock(side_effect=render)) if hls else RenditionStore(runner=Mock(side_effect=render))
                plan = plan_fixture()
                other_plan = plan_fixture("other")
                def produce(handle, check, other=False):
                    if hls:
                        p = other_plan if other else plan
                        return store.get_segment(self.path, (1,), handle, p, p.segments[0], check)
                    return store.produce(self.path, handle, self.choice, check)
                checks = 0
                def waiter_check():
                    nonlocal checks
                    checks += 1
                    if checks >= 2:
                        waiting.set()
                with self.path.open("rb") as a, self.path.open("rb") as b, ThreadPoolExecutor(2) as pool:
                    owner = pool.submit(produce, a, owner_check)
                    try:
                        self.assertTrue(entered.wait(3))
                        waiter = pool.submit(produce, b, waiter_check, True)
                        self.assertTrue(waiting.wait(3))
                        revoked.set()
                    finally:
                        release.set()
                    with self.assertRaisesRegex(RuntimeError, "private owner"):
                        owner.result(5)
                    with self.assertRaisesRegex(RenditionError, "segment_retry" if hls else "render_retry"):
                        waiter.result(5)
                    self.assertEqual(0, store._bytes)
                    self.assertIsNotNone(produce(b, Mock(), True))
                    self.assertEqual(2, store.runner.call_count)

    def test_waiter_revocation_does_not_cancel_valid_producer(self):
        entered, release, waiting, revoked = (threading.Event() for _ in range(4))
        def render(*args):
            entered.set()
            self.assertTrue(release.wait(5))
            return mp4_data()
        store = RenditionStore(runner=Mock(side_effect=render))
        checks = 0
        def waiter_check():
            nonlocal checks
            checks += 1
            if checks >= 2:
                waiting.set()
            if revoked.is_set():
                raise RuntimeError("waiter revoked")
        with self.path.open("rb") as a, self.path.open("rb") as b, ThreadPoolExecutor(2) as pool:
            owner = pool.submit(store.produce, self.path, a, self.choice, Mock())
            try:
                self.assertTrue(entered.wait(3))
                waiter = pool.submit(store.produce, self.path, b, self.choice, waiter_check)
                self.assertTrue(waiting.wait(3))
                revoked.set()
                with self.assertRaisesRegex(RuntimeError, "waiter revoked"):
                    waiter.result(3)
            finally:
                release.set()
            self.assertIs(owner.result(5), store.produce(self.path, b, self.choice, Mock()))
        self.assertEqual(1, store.runner.call_count)


class SharedMediaIntegrationTests(unittest.IsolatedAsyncioTestCase):
    setUp = session_fixture.ViewerSessionTests.setUp
    request = session_fixture.ViewerSessionTests.request
    admit = session_fixture.ViewerSessionTests.admit
    tuning_channels = session_fixture.ViewerSessionTests.tuning_channels

    async def test_compatible_viewers_share_bytes_but_not_urls_or_revisions(self):
        from fs42.live_tv.probe import MediaProbeCache
        from test.test_live_tv_rendition import metadata

        self.tuning_channels()
        a, b = await self.admit(channel_number=7), await self.admit(channel_number=9)
        aid, at = a["viewer_id"], a["credential"]["token"].encode()
        bid, bt = b["viewer_id"], b["credential"]["token"].encode()
        delivery = self.app.app.media_delivery
        registry = self.app.app.viewer_registry
        delivery._probe_cache = MediaProbeCache(runner=Mock(return_value=metadata(container="matroska,webm")))
        runner = Mock(return_value=mp4_data())
        delivery._renditions = RenditionStore(runner=runner)
        # Windows path-stat creation time can differ from descriptor stat on
        # the same freshly written fixture. Normalize the fixture snapshot to
        # a real descriptor stat, without bypassing media's identity checks.
        original_source = delivery._source
        def source_snapshot(source):
            path, info, mime = original_source(source)
            if os.name == "nt":
                with path.open("rb") as handle:
                    info = os.fstat(handle.fileno())
            return path, info, mime
        with patch.object(delivery, "_source", side_effect=source_snapshot):
            raw_a, raw_b = delivery.issue(aid, at), delivery.issue(bid, bt)
            first, second = await asyncio.gather(
                asyncio.to_thread(delivery.prepare, aid, at, raw_a.media_id),
                asyncio.to_thread(delivery.prepare, bid, bt, raw_b.media_id))
            self.assertEqual(1, runner.call_count)
            self.assertNotEqual(first.media_id, second.media_id)
            self.assertEqual(first.seek_ms, second.seek_ms)
            self.assertEqual(first.anchor_server_ms, second.anchor_server_ms)
            path_a = first.media_url.removeprefix("/live-tv/v1")
            path_b = second.media_url.removeprefix("/live-tv/v1")
            self.assertEqual(401, (await self.request(path_a, "GET", b"viewer", bt.decode()))[0])
            forged = path_a.replace(aid, bid)
            self.assertEqual(409, (await self.request(forged, "GET", b"viewer", bt.decode()))[0])
            reads = await asyncio.gather(*[self.request(path, "GET", b"viewer", token.decode(),
                                                       extra=((b"range", b"bytes=0-7"),))
                                           for path, token in ((path_a, at), (path_b, bt))])
            self.assertEqual([(206, mp4_data()[:8])] * 2, [(r[0], r[2]) for r in reads])
            registry.command(aid, at, {"command_id": "retune-a", "expected_playback_revision": 0,
                                       "action": "tune", "args": {"channel_number": 9}})
            self.assertEqual(409, (await self.request(path_a, "GET", b"viewer", at.decode()))[0])
            self.assertEqual(200, (await self.request(path_b, "GET", b"viewer", bt.decode()))[0])
            with self.assertRaises(MediaError):
                delivery.prepare(aid, at, raw_a.media_id)
            self.assertEqual(1, runner.call_count)
