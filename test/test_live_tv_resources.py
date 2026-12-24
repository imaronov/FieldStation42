"""Configured resource enforcement without altering viewer or schedule state."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import AsyncMock, Mock, patch

from fs42.live_tv.app import create_app
from fs42.live_tv.hls import HLSStore
from fs42.live_tv.media import MediaError
from fs42.live_tv.rendition import DeliveryChoice, RenditionStore
from fs42.live_tv.resources import BandwidthBudget, ResourceLimit, TranscodeBudget
from fs42.live_tv.service import run_backend
from test import test_live_tv_sessions as session_fixture
from test.test_live_tv_hls import plan_fixture, ts_data
from test.test_live_tv_rendition import metadata, mp4_data


class BudgetTests(unittest.TestCase):
    def test_bandwidth_is_atomic_across_viewer_requests_and_aggregate(self):
        now = [0.0]
        budget = BandwidthBudget(8, 12, 3, 1000, monotonic=lambda: now[0])
        self.assertEqual(0, budget.try_consume("A", 1000))
        self.assertEqual(.5, budget.try_consume("A", 500))
        # A denied same-viewer request did not debit the aggregate bucket.
        self.assertAlmostEqual(500 / 1500, budget.try_consume("B", 500))
        now[0] += .5
        self.assertEqual(0, budget.try_consume("B", 500))
        self.assertEqual(0, budget.try_consume("A", 250))
        self.assertGreater(budget.try_consume("C", 1), 0)
        now[0] += 1
        self.assertEqual(0, budget.try_consume("C", 1000))
        self.assertEqual({"C"}, set(budget._viewers))

    def test_concurrent_parallel_requests_cannot_multiply_capacity(self):
        budget = BandwidthBudget(8, 8, 3, 1000, monotonic=lambda: 0)
        with ThreadPoolExecutor(12) as pool:
            results = list(pool.map(lambda i: budget.try_consume(str(i % 3), 100), range(30)))
        self.assertEqual(10, results.count(0))
        self.assertEqual(0, budget._total[0])

    def test_configured_limits_reach_service_and_invalid_values_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            def serve(app, listener):
                registry, media = app.app.viewer_registry, app.app.media_delivery
                self.assertEqual(2, registry.max_viewers)
                self.assertEqual(4, media._transcode_budget.maximum)
                self.assertEqual(3 * 1024 * 1024, media._segment_cache_bytes)
                self.assertEqual(1000 * 125, media._bandwidth.viewer_rate)
                self.assertEqual(1500 * 125, media._bandwidth.total_rate)
            self.assertTrue(run_backend({"enabled": True, "max_viewers": 2,
                                        "max_concurrent_transcodes": 4, "segment_cache_mb": 3,
                                        "max_bitrate_kbps": 1000, "max_total_bandwidth_kbps": 1500},
                                       Path(d) / "runtime", serve))
        for args in ((0, 1, 1, 1), (1, 0, 1, 1), (True, 1, 1, 1)):
            with self.assertRaises(ValueError):
                BandwidthBudget(*args)
        with self.assertRaises(ValueError):
            TranscodeBudget(-1)

    def test_shared_transcode_permits_remux_and_cache_hits(self):
        budget = TranscodeBudget(1)
        entered, release = threading.Event(), threading.Event()
        def render(path, handle, choice, check):
            if choice.mode == "transcode":
                entered.set()
                self.assertTrue(release.wait(5))
            return mp4_data()
        progressive = RenditionStore(runner=Mock(side_effect=render), budget=budget)
        hls = HLSStore(runner=Mock(return_value=ts_data()), budget=budget)
        plan = plan_fixture()
        choice = DeliveryChoice("transcode", "video/mp4", 0, 1, 0, 6000)
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "source.mkv"
            path.write_bytes(b"source")
            with path.open("rb") as a, path.open("rb") as b, ThreadPoolExecutor(1) as pool:
                # Initial HLS output is retained and must not acquire a permit again.
                segment = hls.get_segment(path, (1,), b, plan, plan.segments[0], Mock())
                pending = pool.submit(progressive.produce, path, a, choice, Mock())
                try:
                    self.assertTrue(entered.wait(3))
                    self.assertIs(segment, hls.get_segment(path, (1,), b, plan, plan.segments[0], Mock()))
                    with self.assertRaisesRegex(ResourceLimit, "TRANSCODE_LIMIT"):
                        hls.get_segment(path, (1,), b, plan, plan.segments[1], Mock())
                    with self.assertRaisesRegex(ResourceLimit, "TRANSCODE_LIMIT"):
                        progressive.produce(path, b, replace(choice, source_end_ms=7000), Mock())
                    self.assertEqual(mp4_data(), progressive.produce(path, b, replace(choice, mode="remux"), Mock()))
                finally:
                    release.set()
                pending.result(5)
                self.assertIsNotNone(hls.get_segment(path, (1,), b, plan, plan.segments[1], Mock()))
                self.assertEqual(0, budget._active)
                self.assertEqual(0, budget._remux)
                # An unsuccessful owner must release the common permit.
                hls.runner.side_effect = RuntimeError("revoked")
                with self.assertRaisesRegex(RuntimeError, "revoked"):
                    hls.get_segment(path, (1,), b, plan, plan.segments[2], Mock())
                self.assertEqual(0, budget._active)

    def test_segment_cache_byte_limit_and_oversized_valid_segment(self):
        data = ts_data()
        store = HLSStore(max_bytes=len(data), runner=Mock(return_value=data), budget=TranscodeBudget(1))
        plan = plan_fixture()
        with tempfile.TemporaryFile() as handle:
            for i in (0, 1, 0):
                store.get_segment("source.mkv", (1,), handle, plan, plan.segments[i], Mock())
                self.assertLessEqual(store._bytes, len(data))
            self.assertEqual(3, store.runner.call_count)
            store.runner.return_value = data * 2
            result = store.get_segment("source.mkv", (1,), handle, plan, plan.segments[2], Mock())
            self.assertEqual(data * 2, result.data)
            self.assertEqual(len(data), store._bytes)
            store.get_segment("source.mkv", (1,), handle, plan, plan.segments[2], Mock())
            self.assertEqual(5, store.runner.call_count)


class ResourceIntegrationTests(unittest.IsolatedAsyncioTestCase):
    setUp = session_fixture.ViewerSessionTests.setUp
    request = session_fixture.ViewerSessionTests.request
    admit = session_fixture.ViewerSessionTests.admit

    def setup_app(self, **limits):
        self.app = create_app(self.owner, self.clock, resolver=self.resolver, **limits)
        delivery = self.app.app.media_delivery
        # Normalize only the Windows fixture path stat, retaining the real
        # descriptor identity, authorization, range and revision checks.
        original = delivery._source
        def snapshot(source):
            path, info, mime = original(source)
            if os.name == "nt":
                with path.open("rb") as handle:
                    info = os.fstat(handle.fileno())
            return path, info, mime
        patcher = patch.object(delivery, "_source", side_effect=snapshot)
        patcher.start()
        self.addCleanup(patcher.stop)
        return delivery

    async def test_admission_release_and_authorized_http_bandwidth_responses(self):
        delivery = self.setup_app(max_viewers=1, session_timeout_seconds=2,
                                  max_bitrate_kbps=8, max_total_bandwidth_kbps=8)
        a = await self.admit(channel_number=7)
        viewer, token = a["viewer_id"], a["credential"]["token"]
        self.assertEqual(429, (await self.request(body=b'{"channel_number":7}'))[0])
        ref = delivery.issue(viewer, token.encode())
        url = ref.media_url.removeprefix("/live-tv/v1")
        debit = AsyncMock()
        with patch.object(delivery._bandwidth, "consume", debit):
            self.assertEqual(401, (await self.request(url, "GET", b"viewer", "wrong"))[0])
            self.assertEqual(200, (await self.request(url, "HEAD", b"viewer", token))[0])
            debit.assert_not_awaited()
            response = await self.request(url, "GET", b"viewer", token,
                                          extra=((b"range", b"bytes=1-3"),))
            self.assertEqual((206, b"est"), (response[0], response[2]))
            debit.assert_awaited_once_with(viewer, 3, timeout=1)
            debit.reset_mock()
            with patch.object(delivery._bandwidth, "chunk_bytes", 2):
                response = await self.request(url, "GET", b"viewer", token)
            self.assertEqual((200, b"test-media"), (response[0], response[2]))
            self.assertEqual(5, debit.await_count)
            self.assertEqual(10, sum(call.args[1] for call in debit.await_args_list))
            debit.side_effect = ResourceLimit("BANDWIDTH_LIMIT", 1500)
            status, headers, body = await self.request(url, "GET", b"viewer", token)
            self.assertEqual((429, b"2"), (status, headers[b"retry-after"]))
            self.assertEqual("BANDWIDTH_LIMIT", json.loads(body)["code"])
        self.now += 2000
        self.assertEqual(401, (await self.request(url, "GET", b"viewer", token))[0])
        self.assertNotEqual(viewer, (await self.admit(channel_number=7))["viewer_id"])

    async def test_zero_transcodes_refuses_encoding_and_recovery_falls_back_to_direct(self):
        delivery = self.setup_app(max_concurrent_transcodes=0)
        a = await self.admit(channel_number=7)
        viewer, token = a["viewer_id"], a["credential"]["token"].encode()
        raw = delivery.issue(viewer, token)
        delivery._probe_cache = Mock()
        delivery._probe_cache.get.return_value = metadata(duration="120")
        with self.assertRaises(MediaError) as error:
            delivery.prepare(viewer, token, raw.media_id)
        self.assertEqual((429, "TRANSCODE_LIMIT"), (error.exception.status, error.exception.code))
        body = json.dumps({"reason": "retry", "delivery": "hls", "playback_revision": 0}).encode()
        path = f"/viewers/{viewer}/recovery"
        status, headers, result = await self.request(path, "POST", b"viewer", token.decode(), body)
        self.assertEqual((429, b"1"), (status, headers[b"retry-after"]))
        self.assertEqual("TRANSCODE_LIMIT", json.loads(result)["code"])
        # A different authorized viewer may still use direct play.
        b = await self.admit(channel_number=7)
        delivery._probe_cache.get.return_value = metadata(duration="60")
        status, _, result = await self.request(f"/viewers/{b['viewer_id']}/recovery", "POST", b"viewer",
                                               b["credential"]["token"], body)
        result = json.loads(result)
        self.assertEqual((200, "progressive", "direct"), (status, result["attempted_delivery"], result["plan"]["mode"]))
        delivery._probe_cache.get.return_value = metadata("matroska,webm", "60")
        with patch("fs42.live_tv.rendition.render", return_value=mp4_data()) as render:
            remux = delivery.prepare(viewer, token, raw.media_id)
        self.assertEqual("remux", remux.mode)
        render.assert_called_once()
        self.assertEqual(0, delivery._transcode_budget._active)
        self.assertEqual(0, delivery._transcode_budget._remux)

    async def test_hls_cache_configuration_and_busy_segment_response(self):
        delivery = self.setup_app(max_concurrent_transcodes=1, segment_cache_mb=2)
        a = await self.admit(channel_number=7)
        viewer, token = a["viewer_id"], a["credential"]["token"].encode()
        delivery._probe_cache = Mock()
        delivery._probe_cache.get.return_value = metadata()
        raw = delivery.issue(viewer, token)
        ref = delivery.prepare_hls(viewer, token, raw.media_id)
        self.assertEqual(2 * 1024 * 1024, delivery._hls._max_bytes)
        self.assertIs(delivery._transcode_budget, delivery._hls._budget)
        plan = delivery._hls.plan(viewer, ref.media_id, self.now)
        segment_path = ref.media_url.removeprefix("/live-tv/v1").rsplit("/", 1)[0] + "/segments/" + plan.segments[0].segment_id
        delivery._transcode_budget.acquire("transcode")
        try:
            status, headers, body = await self.request(segment_path, "GET", b"viewer", token.decode())
            self.assertEqual((429, b"1"), (status, headers[b"retry-after"]))
            self.assertEqual("TRANSCODE_LIMIT", json.loads(body)["code"])
        finally:
            delivery._transcode_budget.release("transcode")
        delivery._hls.runner = Mock(return_value=ts_data())
        self.assertEqual(200, (await self.request(segment_path, "GET", b"viewer", token.decode()))[0])
        delivery._transcode_budget.acquire("transcode")
        try:
            self.assertEqual(200, (await self.request(segment_path, "GET", b"viewer", token.decode()))[0])
            delivery._hls.runner.assert_called_once()
        finally:
            delivery._transcode_budget.release("transcode")
