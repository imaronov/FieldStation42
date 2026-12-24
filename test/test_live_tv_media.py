"""Private media route, authorization, byte ranges and source lifetime."""

import asyncio
import json
from dataclasses import replace
import importlib.util
import http.client
import time
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from fs42.live_tv.app import create_app
from fs42.live_tv.clock import ServerClock
from fs42.live_tv.discovery import EndpointOwner
from fs42.live_tv.media import CHUNK_BYTES, MediaError, ViewerMediaContext
from fs42.live_tv.playback import ScheduledMedia
from fs42.live_tv.timeline import PlaybackTiming


NOW = 1760000000000


class MediaTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / "private-source.mp4"
        self.data = bytes(range(256)) * 4
        self.path.write_bytes(self.data)
        self.owner = EndpointOwner(self.root / "runtime")
        self.owner.__enter__()
        self.addCleanup(self.owner.close)
        self.now = NOW
        self.clock = ServerClock(lambda: self.now * 1_000_000)
        self.contexts = {
            "viewerA": ViewerMediaContext("viewerA", 7, 1, NOW + 120000),
            "viewerB": ViewerMediaContext("viewerB", 7, 1, NOW + 120000),
        }
        self.tokens = {"viewerA": b"token-A", "viewerB": b"token-B"}
        self.timing = PlaybackTiming(NOW - 5000, NOW + 60000, NOW - 5000, NOW + 60000,
                                     15000, 5000, NOW + 60000, 80000)
        self.media = ScheduledMedia(str(self.path), 2, "feature", "video", False, "Test", False, self.timing)
        self.revision = "schedule-1"
        self.status = "playing"
        self.resolver = Mock()
        self.resolver.resolve_now.side_effect = self.lookup
        self.app = create_app(self.owner, self.clock, authorize_viewer=self.authorize, resolver=self.resolver)
        self.delivery = self.app.app.media_delivery
        self.ref = self.delivery.issue("viewerA", self.tokens["viewerA"])
        self.url = self.ref.media_url.replace("/live-tv/v1/", "/internal/v1/", 1)

    async def asyncSetUp(self):
        asyncio.get_running_loop().set_debug(False)

    def authorize(self, viewer_id, token):
        return self.contexts.get(viewer_id) if token == self.tokens.get(viewer_id) else None

    def lookup(self, channel):
        return SimpleNamespace(channel_number=channel, media=self.media, status=self.status,
                               schedule_revision=self.revision, server_time_ms=self.now)

    def scope(self, method="GET", path=None, actor=b"viewer", token=b"token-A", extra=(), **overrides):
        return {"type": "http", "method": method, "path": path or self.url, "query_string": b"",
                "client": ("127.0.0.1", 12345),
                "headers": [(b"x-fs42-internal-token", self.owner.endpoint.token.encode("ascii")),
                            (b"x-fs42-actor", actor), (b"x-fs42-request-id", b"media-test"),
                            *(([(b"x-fs42-session-token", token)] if token is not None else [])),
                            *extra], **overrides}

    async def request(self, scope=None, app=None, on_send=None, body=b""):
        msgs = []
        queue = asyncio.Queue()
        queue.put_nowait({"type": "http.request", "body": body, "more_body": False})
        async def send(message):
            msgs.append(message)
            if on_send:
                on_send(message, queue)
        await (app or self.app)(scope or self.scope(), queue.get, send)
        return msgs[0]["status"], dict(msgs[0]["headers"]), b"".join(m.get("body", b"") for m in msgs[1:])

    def hls_setup(self):
        from fs42.live_tv.probe import MediaProbeCache
        from fs42.live_tv.hls import HLSStore
        from test.test_live_tv_rendition import metadata
        from test.test_live_tv_hls import ts_data
        self.delivery._probe_cache = MediaProbeCache(runner=Mock(return_value=metadata()))
        runner = Mock(return_value=ts_data())
        self.delivery._hls = HLSStore(runner=runner)
        return runner

    def recovery_setup(self):
        from fs42.live_tv.recovery import MediaRecoveryGate
        self.mono = 0
        self.delivery._recovery_gate = MediaRecoveryGate(clock=lambda: self.mono)
        return self.hls_setup()

    async def recovery_request(self, reason="buffering", delivery="hls", revision=1, **scope):
        path = "/internal/v1/viewers/viewerA/recovery"
        body = json.dumps({"reason": reason, "delivery": delivery, "playback_revision": revision}).encode()
        status, _, raw = await self.request(self.scope("POST", path=path, **scope), body=body)
        return status, json.loads(raw)

    async def test_recovery_program_metadata_uses_validated_selection(self):
        from fs42.live_tv.rendition import DeliveryReference
        # Exercise real selection/revision checks while substituting only
        # media preparation (no FFmpeg executable or decoder is necessary).
        prepared = DeliveryReference(self.ref.media_id, self.ref.media_url,
                                     self.ref.valid_until_ms, "direct", "video/mp4",
                                     15000, 80000, NOW - 5000, 5000)
        with patch.object(self.delivery, 'prepare', return_value=prepared):
            status, result = await self.recovery_request(reason="retry", delivery="progressive")
        self.assertEqual(200, status)
        self.assertEqual({"title": "Test", "schedule_revision": self.revision,
                          "program_start_ms": self.timing.program_start_ms,
                          "program_end_ms": self.timing.program_end_ms}, result["program"])
        self.assertNotIn(str(self.path), json.dumps(result))

    async def test_recovery_fresh_seek_cache_and_progressive_fallback(self):
        from fs42.live_tv.rendition import RenditionStore
        from test.test_live_tv_rendition import mp4_data
        runner = self.recovery_setup()
        status, result = await self.recovery_request()
        self.assertEqual((200, "playing", 5000), (status, result["status"], result["plan"]["seek_ms"]))
        self.assertEqual({"title": "Test", "schedule_revision": self.revision,
                          "program_start_ms": self.timing.program_start_ms,
                          "program_end_ms": self.timing.program_end_ms}, result["program"])
        first = result["plan"]
        async def first_segment(plan):
            url = plan["media_url"].replace("/live-tv/v1", "/internal/v1")
            response = await self.request(self.scope(path=url))
            rel = next(x for x in response[2].decode().splitlines() if x.startswith("segments/"))
            return await self.request(self.scope(path=url.rsplit("/",1)[0]+"/"+rel))
        self.assertEqual(200, (await first_segment(first))[0])
        self.assertEqual(429, (await self.recovery_request())[0])
        self.mono = 2
        self.now += 2000
        self.media = replace(self.media, timing=replace(self.timing, live_offset_ms=7000))
        status, result = await self.recovery_request(reason="stale_plan")
        self.assertEqual((200, 7000, first["anchor_server_ms"]),
                         (status, result["plan"]["seek_ms"], result["plan"]["anchor_server_ms"]))
        self.assertNotEqual(first["media_url"], result["plan"]["media_url"])
        self.assertEqual(200, (await first_segment(result["plan"]))[0])
        self.assertEqual(1, runner.call_count)
        self.mono = 5
        self.delivery._renditions = RenditionStore(runner=Mock(return_value=mp4_data()))
        status, result = await self.recovery_request(reason="media_error")
        self.assertEqual((200, "progressive", "transcode", 7000, 1),
                         (status, result["attempted_delivery"], result["plan"]["mode"],
                          result["plan"]["seek_ms"], result["plan"]["audio_track"]))

    async def test_recovery_schedule_and_render_failure(self):
        from fs42.live_tv.probe import ProbeError
        runner = self.recovery_setup()
        self.media = None
        self.status = "building_schedule"
        status, result = await self.recovery_request()
        self.assertEqual((200, "building_schedule", None), (status, result["status"], result["plan"]))
        self.mono = 2
        self.status = "off_air"
        status, result = await self.recovery_request()
        self.assertEqual((200, "off_air", None), (status, result["status"], result["plan"]))
        self.mono = 5
        self.status = "playing"
        self.media = ScheduledMedia(str(self.path), 2, "feature", "video", False, "Test", False, self.timing)
        self.delivery._probe_cache._runner = Mock(side_effect=ProbeError("probe_failed"))
        status, result = await self.recovery_request()
        self.assertEqual((200, "technical_difficulty", None), (status, result["status"], result["plan"]))
        self.assertEqual(0, runner.call_count)
        self.mono = 10
        self.hls_setup()
        status, result = await self.recovery_request(reason="retry")
        self.assertEqual((200, "playing"), (status, result["status"]))

    async def test_recovery_crosses_boundary_preserving_selected_tracks(self):
        from fs42.live_tv.probe import MediaProbeCache
        from fs42.live_tv.subtitles import SubtitleStore
        from test.test_live_tv_rendition import metadata
        self.recovery_setup()
        self.contexts["viewerA"] = replace(self.contexts["viewerA"], quality="480p",
                                           audio_track=4, subtitle_track=5)
        meta = metadata(extra=[{"index": 4, "codec_type": "audio", "codec_name": "ac3"},
                               {"index": 5, "codec_type": "subtitle", "codec_name": "subrip"}])
        self.delivery._probe_cache = MediaProbeCache(runner=Mock(return_value=meta))
        self.delivery._subtitles = SubtitleStore(runner=Mock(return_value=b"WEBVTT\n\n00:01.000 --> 00:20.000\nCaption\n"))
        code, first = await self.recovery_request(reason="retry")
        self.assertEqual(200, code)
        self.assertEqual((4, 5, "480p"), (first["plan"]["audio_track"], first["plan"]["subtitle_track"],
                                          first["plan"]["quality"]))
        self.mono = 2
        self.now = NOW + 62000
        self.timing = PlaybackTiming(NOW + 60000, NOW + 90000, NOW + 60000, NOW + 90000,
                                     0, 2000, NOW + 90000, 30000)
        self.media = replace(self.media, timing=self.timing, entry_index=3, content_type="commercial")
        self.revision = "schedule-2"
        code, second = await self.recovery_request(reason="ended")
        plan = second["plan"]
        self.assertEqual((200, 2000, NOW + 60000, 0, 30000, 4, 5, "480p"),
                         (code, plan["seek_ms"], plan["anchor_server_ms"], plan["source_start_ms"],
                          plan["source_end_ms"], plan["audio_track"], plan["subtitle_track"], plan["quality"]))
        old_url = first["plan"]["media_url"].replace("/live-tv/v1", "/internal/v1")
        self.assertEqual(409, (await self.request(self.scope(path=old_url)))[0])
        subtitle_url = plan["subtitle_url"].replace("/live-tv/v1", "/internal/v1")
        self.assertEqual(200, (await self.request(self.scope(path=subtitle_url)))[0])

    async def test_recovery_retries_failed_hls_segment_without_caching_failure(self):
        from fs42.live_tv.rendition import RenditionError
        from test.test_live_tv_hls import ts_data
        runner = self.recovery_setup()
        runner.side_effect = [RenditionError("render_failed"), ts_data()]
        async def segment(plan):
            url = plan["media_url"].replace("/live-tv/v1", "/internal/v1")
            response = await self.request(self.scope(path=url))
            rel = next(x for x in response[2].decode().splitlines() if x.startswith("segments/"))
            return await self.request(self.scope(path=url.rsplit("/",1)[0]+"/"+rel))
        _, first = await self.recovery_request(reason="retry")
        self.assertEqual(503, (await segment(first["plan"]))[0])
        self.mono = 2
        _, second = await self.recovery_request(reason="stale_plan")
        self.assertEqual(200, (await segment(second["plan"]))[0])
        self.assertEqual(2, runner.call_count)
        self.assertEqual(200, (await segment(second["plan"]))[0])
        self.assertEqual(2, runner.call_count)

    async def test_recovery_disconnect_cancels_and_releases_permit(self):
        import threading
        from fs42.live_tv.probe import MediaProbeCache
        from test.test_live_tv_rendition import metadata
        self.recovery_setup()
        entered, release = threading.Event(), threading.Event()
        def probe(*args):
            entered.set()
            release.wait(3)
            return metadata()
        self.delivery._probe_cache = MediaProbeCache(runner=probe)
        queue = asyncio.Queue()
        queue.put_nowait({"type":"http.request", "body":b'{"reason":"retry","delivery":"hls","playback_revision":1}'})
        sent = []
        async def send(message):
            sent.append(message)
        job = asyncio.create_task(self.app(self.scope("POST", path="/internal/v1/viewers/viewerA/recovery"),
                                          queue.get, send))
        try:
            self.assertTrue(await asyncio.to_thread(entered.wait, 3))
            queue.put_nowait({"type": "http.disconnect"})
            await asyncio.sleep(.05)
        finally:
            release.set()
        await asyncio.wait_for(job, 5)
        self.assertEqual([], sent)
        self.mono = 2
        status, result = await self.recovery_request(reason="retry")
        self.assertEqual((200, "playing"), (status, result["status"]))

    async def test_recovery_access_and_revision_change(self):
        self.recovery_setup()
        self.assertEqual(401, (await self.recovery_request(token=b"bad"))[0])
        self.assertEqual(403, (await self.recovery_request(actor=b"remote"))[0])
        self.assertEqual(409, (await self.recovery_request(revision=0))[0])
        self.assertEqual(400, (await self.recovery_request(reason="/private/path"))[0])
        path = "/internal/v1/viewers/viewerA/recovery"
        for raw in (b"null", b"{", b"x"*513, b'{"position_ms":1}'):
            self.assertEqual(400, (await self.request(self.scope("POST", path=path), body=raw))[0])
        original = self.delivery._probe_cache._runner
        def change(*args):
            self.contexts["viewerA"] = replace(self.contexts["viewerA"], playback_revision=2)
            return original(*args)
        self.delivery._probe_cache._runner = change
        self.assertEqual(409, (await self.recovery_request())[0])

    async def test_tracks_authorized_sidecar_and_shared_hls(self):
        from fs42.live_tv.probe import MediaProbeCache
        from fs42.live_tv.subtitles import SubtitleStore
        from fs42.live_tv.rendition import RenditionStore
        from test.test_live_tv_rendition import metadata, mp4_data
        runner = self.hls_setup()
        meta = metadata(extra=[
            {"index": 4, "codec_type": "audio", "codec_name": "ac3", "tags": {"language": "spa"}},
            {"index": 5, "codec_type": "subtitle", "codec_name": "subrip",
             "tags": {"language": "ENG"}, "disposition": {"forced": 1}},
            {"index": 6, "codec_type": "subtitle", "codec_name": "hdmv_pgs_subtitle"},
        ])
        self.delivery._probe_cache = MediaProbeCache(runner=Mock(return_value=meta))
        sub = Mock(return_value=b"WEBVTT\n\n00:14.000 --> 00:17.000\n<i>Hello</i>\n\n01:19.000 --> 01:22.000\nEnd\n")
        self.delivery._subtitles = SubtitleStore(runner=sub)
        self.delivery._renditions = RenditionStore(runner=Mock(return_value=mp4_data()))
        tracks = self.delivery.tracks("viewerA", b"token-A", self.ref.media_id)
        self.assertEqual([(1, True), (4, True), (5, True), (6, False)],
                         [(t.index, t.selectable) for t in tracks])
        self.assertEqual(("eng", True), (tracks[2].language, tracks[2].forced))
        with self.assertRaises(MediaError):
            self.delivery.tracks("viewerA", b"bad", self.ref.media_id)

        def prepare(audio, subtitle, hls=True):
            self.contexts["viewerA"] = replace(self.contexts["viewerA"], audio_track=audio, subtitle_track=subtitle)
            raw = self.delivery.issue("viewerA", b"token-A")
            method = self.delivery.prepare_hls if hls else self.delivery.prepare
            return method("viewerA", b"token-A", raw.media_id)

        async def segment(ref):
            url = ref.media_url.replace("/live-tv/v1", "/internal/v1")
            playlist = await self.request(self.scope(path=url))
            self.assertEqual(200, playlist[0])
            rel = next(x for x in playlist[2].decode().splitlines() if x.startswith("segments/"))
            return await self.request(self.scope(path=url.rsplit("/", 1)[0]+"/"+rel))

        first = prepare(4, 5)
        self.assertEqual((4, 5, 5000), (first.audio_track, first.subtitle_track, first.seek_ms))
        self.assertEqual(5, sub.call_args.args[2])
        self.assertEqual(200, (await segment(first))[0])
        self.assertEqual(4, runner.call_args.args[2].audio_index)
        url = first.subtitle_url.replace("/live-tv/v1", "/internal/v1")
        status, headers, body = await self.request(self.scope(path=url))
        self.assertEqual(200, status)
        self.assertEqual(b"text/vtt; charset=utf-8", headers[b"content-type"])
        self.assertEqual(b"private, no-store", headers[b"cache-control"])
        self.assertIn(b"00:00:00.000 --> 00:00:02.000\nHello", body)
        self.assertIn(b"00:01:04.000 --> 00:01:05.000\nEnd", body)
        self.assertEqual((200, b""), (lambda r: (r[0], r[2]))(await self.request(self.scope("HEAD", path=url))))
        self.assertEqual(206, (await self.request(self.scope(path=url, extra=[(b"range", b"bytes=0-5")])))[0])
        self.assertEqual(304, (await self.request(self.scope(path=url, extra=[(b"if-none-match", headers[b"etag"])])))[0])
        self.assertEqual(401, (await self.request(self.scope(path=url, token=b"bad")))[0])
        self.assertEqual(409, (await self.request(self.scope(path=url.replace("viewerA", "viewerB"), token=b"token-B")))[0])
        self.assertEqual(403, (await self.request(self.scope(path=url, actor=b"remote")))[0])
        off = prepare(4, None)
        self.assertIsNone(off.subtitle_url)
        self.assertEqual(409, (await self.request(self.scope(path=url)))[0])
        self.assertEqual(200, (await segment(off))[0])
        self.assertEqual(1, runner.call_count)
        other = prepare(1, None)
        self.assertEqual(200, (await segment(other))[0])
        self.assertEqual(2, runner.call_count)
        progressive = prepare(4, 5, False)
        self.assertEqual((4, 5, first.anchor_server_ms, first.seek_ms),
                         (progressive.audio_track, progressive.subtitle_track,
                          progressive.anchor_server_ms, progressive.seek_ms))
        purl = progressive.subtitle_url.replace("/live-tv/v1", "/internal/v1")
        self.assertEqual(200, (await self.request(self.scope(path=purl)))[0])
        self.revision = "schedule-2"
        self.assertEqual(409, (await self.request(self.scope(path=purl)))[0])
        for audio, subtitle in [(5, None), (1, 6), (99, None), (1, 99)]:
            with self.assertRaises(MediaError):
                prepare(audio, subtitle)

    async def test_quality_replan_preserves_live_seek_and_invalidates_old_urls(self):
        runner = self.hls_setup()
        self.contexts["viewerA"] = replace(self.contexts["viewerA"], quality="480p")
        raw = self.delivery.issue("viewerA", b"token-A")
        self.assertNotEqual(self.ref.media_id, raw.media_id)
        first = self.delivery.prepare_hls("viewerA", b"token-A", raw.media_id)
        self.assertEqual("480p", first.quality)
        first_url = first.media_url.replace("/live-tv/v1", "/internal/v1")
        first_list = await self.request(self.scope(path=first_url))
        segment = next(s for s in first_list[2].decode().splitlines() if s.startswith("segments/"))
        first_segment = first_url.rsplit("/", 1)[0] + "/" + segment
        self.assertEqual(200, (await self.request(self.scope(path=first_segment)))[0])
        self.assertEqual("480p", runner.call_args.args[2].quality.name)
        self.contexts["viewerA"] = replace(self.contexts["viewerA"], quality="720p")
        # A trusted change invalidates the old representation even if a future
        # registry forgot to increment the playback revision.
        self.assertEqual(409, (await self.request(self.scope(path=first_url)))[0])
        self.assertEqual(409, (await self.request(self.scope(path=first_segment)))[0])
        updated = self.delivery.issue("viewerA", b"token-A")
        second = self.delivery.prepare_hls("viewerA", b"token-A", updated.media_id)
        self.assertEqual(("720p", first.anchor_server_ms, first.seek_ms, first.source_end_ms),
                         (second.quality, second.anchor_server_ms, second.seek_ms, second.source_end_ms))
        second_url = second.media_url.replace("/live-tv/v1", "/internal/v1")
        second_list = await self.request(self.scope(path=second_url))
        segment = next(s for s in second_list[2].decode().splitlines() if s.startswith("segments/"))
        self.assertEqual(200, (await self.request(self.scope(path=second_url.rsplit("/",1)[0]+"/"+segment)))[0])
        self.assertEqual(2, runner.call_count)
        self.assertEqual("720p", runner.call_args.args[2].quality.name)
        self.contexts["viewerA"] = replace(self.contexts["viewerA"], audio_only=True)
        updated = self.delivery.issue("viewerA", b"token-A")
        audio = self.delivery.prepare_hls("viewerA", b"token-A", updated.media_id)
        self.assertTrue(audio.audio_only)
        plan = self.delivery._hls.plan("viewerA", audio.media_id, NOW)
        self.assertIsNone(plan.video_index)
        self.assertEqual(1, plan.audio_index)

    async def test_progressive_quality_and_configured_cap(self):
        from fs42.live_tv.rendition import RenditionStore
        from test.test_live_tv_rendition import mp4_data
        self.hls_setup()
        runner = Mock(return_value=mp4_data())
        self.delivery._renditions = RenditionStore(runner=runner)
        self.delivery._max_resolution = "480p"
        self.contexts["viewerA"] = replace(self.contexts["viewerA"], quality="2160p")
        raw = self.delivery.issue("viewerA", b"token-A")
        ref = self.delivery.prepare("viewerA", b"token-A", raw.media_id)
        self.assertEqual(("480p", "transcode"), (ref.quality, ref.mode))
        self.assertEqual(480, runner.call_args.args[2].quality.height)
        self.contexts["viewerA"] = replace(self.contexts["viewerA"], quality="invalid")
        with self.assertRaises(MediaError) as denied:
            self.delivery.issue("viewerA", b"token-A")
        self.assertEqual(401, denied.exception.status)

    async def test_hls_playlist_segments_range_and_shared_viewers(self):
        runner = self.hls_setup()
        a = self.delivery.prepare_hls("viewerA", b"token-A", self.ref.media_id)
        b_raw = self.delivery.issue("viewerB", b"token-B")
        b = self.delivery.prepare_hls("viewerB", b"token-B", b_raw.media_id)
        self.assertEqual((15000, 80000, NOW-5000, 5000),
                         (a.source_start_ms, a.source_end_ms, a.anchor_server_ms, a.seek_ms))
        a_url = a.media_url.replace("/live-tv/v1", "/internal/v1")
        b_url = b.media_url.replace("/live-tv/v1", "/internal/v1")
        a_list = await self.request(self.scope(path=a_url))
        b_list = await self.request(self.scope(path=b_url, token=b"token-B"))
        self.assertEqual(200, a_list[0])
        self.assertEqual(b"application/vnd.apple.mpegurl", a_list[1][b"content-type"])
        self.assertEqual(b"private, no-store", a_list[1][b"cache-control"])
        self.assertIn(b"#EXTINF:5.000,", a_list[2])
        self.assertEqual(0, runner.call_count)
        def first_segment(result, url):
            line = next(line for line in result[2].decode().splitlines() if line.startswith("segments/"))
            return url.rsplit("/", 1)[0] + "/" + line
        a_seg, b_seg = first_segment(a_list, a_url), first_segment(b_list, b_url)
        a_data = await self.request(self.scope(path=a_seg, extra=[(b"range", b"bytes=1-2")]))
        self.assertEqual((206, b"xx"), (a_data[0], a_data[2]))
        self.assertEqual(b"video/mp2t", a_data[1][b"content-type"])
        b_data = await self.request(self.scope(path=b_seg, token=b"token-B"))
        self.assertEqual(200, b_data[0])
        self.assertEqual(a_data[1][b"etag"], b_data[1][b"etag"])
        self.assertEqual(1, runner.call_count)
        head = await self.request(self.scope(path=a_seg, method="HEAD"))
        self.assertEqual((200, b"564", b""), (head[0], head[1][b"content-length"], head[2]))
        self.assertEqual(304, (await self.request(self.scope(path=a_seg, extra=[
            (b"if-none-match", a_data[1][b"etag"])])))[0])
        self.assertEqual(409, (await self.request(self.scope(path=a_seg.replace("viewerA", "viewerB"),
                                                             token=b"token-B")))[0])
        self.assertEqual(409, (await self.request(self.scope(path=a_seg.rsplit("/", 1)[0]+"/unknown")))[0])
        self.assertEqual(403, (await self.request(self.scope(path=a_url, actor=b"gateway")))[0])
        self.assertEqual(400, (await self.request(self.scope(path=a_url, query_string=b"path=x")))[0])
        self.assertEqual(404, (await self.request(self.scope(path=a_url, method="HEAD")))[0])
        self.revision = "rebuilt"
        self.assertEqual(409, (await self.request(self.scope(path=a_seg)))[0])
        self.assertEqual(1, runner.call_count)

    async def test_hls_disconnect_cancels_producer_without_caching(self):
        import threading
        from test.test_live_tv_hls import ts_data
        runner = self.hls_setup()
        ref = self.delivery.prepare_hls("viewerA", b"token-A", self.ref.media_id)
        url = ref.media_url.replace("/live-tv/v1", "/internal/v1")
        playlist = await self.request(self.scope(path=url))
        segment = next(s for s in playlist[2].decode().splitlines() if s.startswith("segments/"))
        target = url.rsplit("/", 1)[0] + "/" + segment
        entered = threading.Event()
        def until_cancelled(path, handle, plan, segment, check):
            entered.set()
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                check()
                time.sleep(.01)
            self.fail("segment generation was not cancelled")
        runner.side_effect = until_cancelled
        queue, sent = asyncio.Queue(), []
        queue.put_nowait({"type": "http.request", "body": b"", "more_body": False})
        async def send(message):
            sent.append(message)
        task = asyncio.create_task(self.app(self.scope(path=target), queue.get, send))
        try:
            self.assertTrue(await asyncio.to_thread(entered.wait, 5))
            await queue.put({"type": "http.disconnect"})
            await asyncio.wait_for(task, 5)
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        self.assertEqual([], sent)
        runner.side_effect = None
        runner.return_value = ts_data()
        self.assertEqual(200, (await self.request(self.scope(path=target)))[0])
        self.assertEqual(2, runner.call_count)

    async def test_hls_revocation_during_conversion_and_expiry(self):
        from test.test_live_tv_hls import ts_data
        runner = self.hls_setup()
        ref = self.delivery.prepare_hls("viewerA", b"token-A", self.ref.media_id)
        url = ref.media_url.replace("/live-tv/v1", "/internal/v1")
        playlist = await self.request(self.scope(path=url))
        segment = next(s for s in playlist[2].decode().splitlines() if s.startswith("segments/"))
        segment_url = url.rsplit("/", 1)[0] + "/" + segment
        saved = self.contexts["viewerA"]
        def revoke(*args):
            self.contexts.pop("viewerA")
            return ts_data()
        runner.side_effect = revoke
        self.assertEqual(401, (await self.request(self.scope(path=segment_url)))[0])
        self.contexts["viewerA"] = saved
        runner.side_effect = None
        self.assertEqual(200, (await self.request(self.scope(path=segment_url)))[0])
        self.assertEqual(2, runner.call_count)
        self.now = self.timing.valid_until_ms
        self.assertNotEqual(200, (await self.request(self.scope(path=url)))[0])
        self.assertNotEqual(200, (await self.request(self.scope(path=segment_url)))[0])
        self.assertEqual(2, runner.call_count)

    async def test_probe_cache_requires_current_viewer_and_schedule(self):
        from fs42.live_tv.probe import MediaProbeCache
        from test.test_live_tv_probe import normalized
        runner = Mock(return_value=normalized())
        self.delivery._probe_cache = MediaProbeCache(runner=runner)
        with self.assertRaises(MediaError):
            self.delivery.probe("viewerA", b"wrong", self.ref.media_id)
        self.assertEqual(0, runner.call_count)
        first = self.delivery.probe("viewerA", b"token-A", self.ref.media_id)
        other = self.delivery.issue("viewerB", b"token-B")
        with self.assertRaises(MediaError):
            self.delivery.probe("viewerB", b"token-B", self.ref.media_id)
        self.assertIs(first, self.delivery.probe("viewerB", b"token-B", other.media_id))
        self.assertEqual(1, runner.call_count)
        self.revision = "rebuilt"
        with self.assertRaises(MediaError) as stale:
            self.delivery.probe("viewerA", b"token-A", self.ref.media_id)
        self.assertEqual(409, stale.exception.status)
        fresh = self.delivery.issue("viewerA", b"token-A")
        self.assertIs(first, self.delivery.probe("viewerA", b"token-A", fresh.media_id))
        self.now = self.timing.valid_until_ms
        with self.assertRaises(MediaError):
            self.delivery.probe("viewerA", b"token-A", fresh.media_id)
        self.assertEqual(1, runner.call_count)

    async def test_probe_revocation_and_probe_failure_do_not_change_delivery(self):
        from fs42.live_tv.probe import MediaProbeCache, ProbeError
        from test.test_live_tv_probe import normalized
        def revoke(path, handle):
            self.contexts.pop("viewerA")
            return normalized()
        context = self.contexts["viewerA"]
        self.delivery._probe_cache = MediaProbeCache(runner=revoke)
        with self.assertRaises(MediaError) as denied:
            self.delivery.probe("viewerA", b"token-A", self.ref.media_id)
        self.assertEqual(401, denied.exception.status)
        self.contexts["viewerA"] = context
        runner = Mock(side_effect=ProbeError("probe_failed"))
        self.delivery._probe_cache = MediaProbeCache(runner=runner)
        with self.assertRaises(MediaError) as failed:
            self.delivery.probe("viewerA", b"token-A", self.ref.media_id)
        self.assertEqual((503, "MEDIA_UNAVAILABLE"), (failed.exception.status, failed.exception.code))
        response = await self.request(self.scope(extra=[(b"range", b"bytes=0-1")]))
        self.assertEqual((206, self.data[:2]), (response[0], response[2]))
        self.assertEqual(1, runner.call_count)

    async def test_prepared_rendition_uses_schedule_clip_and_range_delivery(self):
        from fs42.live_tv.probe import MediaProbeCache
        from fs42.live_tv.rendition import RenditionStore
        from test.test_live_tv_rendition import metadata, mp4_data
        data = mp4_data()
        runner = Mock(return_value=data)
        self.delivery._probe_cache = MediaProbeCache(runner=Mock(return_value=metadata()))
        self.delivery._renditions = RenditionStore(runner=runner)
        with self.assertRaises(MediaError):
            self.delivery.prepare("viewerA", b"wrong", self.ref.media_id)
        self.assertEqual(0, runner.call_count)
        ref = self.delivery.prepare("viewerA", b"token-A", self.ref.media_id)
        self.assertEqual(("transcode", 15000, 80000, 5000, NOW-5000),
                         (ref.mode, ref.source_start_ms, ref.source_end_ms, ref.seek_ms, ref.anchor_server_ms))
        self.assertNotEqual(ref.media_id, self.ref.media_id)
        path = ref.media_url.replace("/live-tv/v1", "/internal/v1")
        status, headers, body = await self.request(self.scope(path=path, extra=[(b"range", b"bytes=2-9")]))
        self.assertEqual((206, data[2:10]), (status, body))
        self.assertEqual(b"video/mp4", headers[b"content-type"])
        self.assertEqual(f"bytes 2-9/{len(data)}".encode(), headers[b"content-range"])
        head = await self.request(self.scope(path=path, method="HEAD"))
        self.assertEqual((200, str(len(data)).encode(), b""), (head[0], head[1][b"content-length"], head[2]))
        self.assertEqual(304, (await self.request(self.scope(path=path, extra=[(b"if-none-match", headers[b"etag"])])))[0])
        self.assertEqual(1, runner.call_count)
        other_path = path.replace("viewerA", "viewerB")
        self.assertEqual(409, (await self.request(self.scope(path=other_path, token=b"token-B")))[0])
        self.revision = "new-schedule"
        self.assertEqual(409, (await self.request(self.scope(path=path)))[0])

    async def test_prepared_direct_remux_and_revocation_during_conversion(self):
        from fs42.live_tv.probe import MediaProbeCache
        from fs42.live_tv.rendition import RenditionStore, RenditionError
        from test.test_live_tv_rendition import metadata, mp4_data
        self.timing = replace(self.timing, source_offset_ms=0, source_end_ms=65000)
        self.media = replace(self.media, timing=self.timing)
        ref = self.delivery.issue("viewerA", b"token-A")
        self.delivery._probe_cache = MediaProbeCache(runner=Mock(return_value=metadata(duration="60")))
        runner = Mock(return_value=mp4_data())
        self.delivery._renditions = RenditionStore(runner=runner)
        direct = self.delivery.prepare("viewerA", b"token-A", ref.media_id)
        self.assertEqual(("direct", ref.media_id), (direct.mode, direct.media_id))
        self.assertEqual(0, runner.call_count)
        self.delivery._probe_cache = MediaProbeCache(runner=Mock(return_value=metadata("matroska,webm", "60")))
        remux = self.delivery.prepare("viewerA", b"token-A", ref.media_id)
        self.assertEqual("remux", remux.mode)
        self.assertEqual(1, runner.call_count)
        runner.side_effect = RenditionError("render_failed")
        # A compatible repeat must reuse the completed bytes even when a new
        # render would fail. Its private reference must still be independent.
        cached = self.delivery.prepare("viewerA", b"token-A", ref.media_id)
        self.assertEqual("remux", cached.mode)
        self.assertNotEqual(remux.media_id, cached.media_id)
        self.assertEqual(1, runner.call_count)
        self.delivery._renditions = RenditionStore(runner=runner)
        with self.assertRaises(MediaError) as failed:
            self.delivery.prepare("viewerA", b"token-A", ref.media_id)
        self.assertEqual(503, failed.exception.status)
        def revoke(path, handle, choice, check):
            self.contexts.pop("viewerA")
            return mp4_data()
        self.delivery._renditions = RenditionStore(runner=revoke)
        with self.assertRaises(MediaError) as denied:
            self.delivery.prepare("viewerA", b"token-A", ref.media_id)
        self.assertEqual(401, denied.exception.status)

    async def test_full_get_and_head_metadata(self):
        status, headers, body = await self.request()
        self.assertEqual((200, self.data), (status, body))
        self.assertEqual(b"1024", headers[b"content-length"])
        self.assertEqual(b"bytes", headers[b"accept-ranges"])
        self.assertEqual(b"video/mp4", headers[b"content-type"])
        self.assertEqual(b"private, no-store", headers[b"cache-control"])
        self.assertEqual(b"nosniff", headers[b"x-content-type-options"])
        self.assertNotIn(b"private-source", str(headers).encode())
        self.assertNotIn("token-A", self.ref.media_url)
        self.assertNotIn(str(self.path), self.ref.media_url)
        head = await self.request(self.scope(method="HEAD"))
        self.assertEqual((200, headers, b""), head)

    async def test_ranges_and_head(self):
        for value, start, end in [(b"bytes=0-0", 0, 0), (b"bytes=100-119", 100, 119),
                                  (b"bytes=1000-", 1000, 1023), (b"bytes=-10", 1014, 1023),
                                  (b"bytes=1010-999999", 1010, 1023), (b"bytes=-9999", 0, 1023)]:
            with self.subTest(value=value):
                for method in ("GET", "HEAD"):
                    status, headers, body = await self.request(self.scope(method, extra=[(b"range", value)]))
                    self.assertEqual(206, status)
                    self.assertEqual(f"bytes {start}-{end}/1024".encode(), headers[b"content-range"])
                    self.assertEqual(str(end-start+1).encode(), headers[b"content-length"])
                    self.assertEqual(self.data[start:end+1] if method == "GET" else b"", body)
        for value in (b"bytes=1024-", b"bytes=7-6", b"bytes=-0", b"bytes=foo",
                      b"bytes=0-0,2-3", b"bytes=-", b"bytes=999999999999999999999-"):
            status, h, body = await self.request(self.scope(extra=[(b"range", value)]))
            self.assertEqual((416, b"bytes */1024", b""), (status, h[b"content-range"], body))
        status, _, body = await self.request(self.scope(extra=[(b"range", b"items=0-1")]))
        self.assertEqual((200, self.data), (status, body))
        status, _, _ = await self.request(self.scope(extra=[(b"range", b"bytes=0-1"), (b"range", b"bytes=2-3")]))
        self.assertEqual(416, status)

    async def test_conditional_requests_are_authorized(self):
        _, h, _ = await self.request()
        tag = h[b"etag"]
        for key, value in [(b"if-none-match", tag), (b"if-none-match", b"W/" + tag),
                           (b"if-modified-since", h[b"last-modified"])]:
            status, headers, body = await self.request(self.scope(extra=[(key, value), (b"range", b"bytes=0-1")]))
            self.assertEqual((304, b""), (status, body))
            self.assertNotIn(b"content-length", headers)
        status, _, body = await self.request(self.scope(extra=[(b"if-range", tag), (b"range", b"bytes=0-1")]))
        self.assertEqual((206, self.data[:2]), (status, body))
        status, _, body = await self.request(self.scope(extra=[(b"if-range", b'"wrong"'), (b"range", b"bytes=0-1")]))
        self.assertEqual((200, self.data), (status, body))
        status, _, _ = await self.request(self.scope(extra=[(b"if-match", b'"wrong"')]))
        self.assertEqual(412, status)
        self.contexts.pop("viewerA")
        status, _, _ = await self.request(self.scope(extra=[(b"if-none-match", tag)]))
        self.assertEqual(401, status)

    async def test_actor_token_path_and_session_isolation(self):
        before = self.resolver.resolve_now.call_count
        cases = [
            (self.scope(actor=b"remote"), 403), (self.scope(actor=b"admin"), 403),
            (self.scope(actor=b"gateway"), 403), (self.scope(token=None), 401),
            (self.scope(token=b"bad"), 401), (self.scope(token=b"token-B"), 401),
            (self.scope(extra=[(b"x-fs42-session-token", b"token-B")]), 401),
            (self.scope(client=("192.0.2.1", 1)), 401),
            (self.scope(headers=[]), 401),
            (self.scope(path=self.url + "/../private-source.mp4"), 404),
            (self.scope(path=self.url.replace(self.ref.media_id, "%2fetc")), 404),
            (self.scope(query_string=b"path=conf.json"), 400),
            (self.scope(method="POST"), 404),
        ]
        for scope, expected in cases:
            with self.subTest(expected=expected, path=scope["path"]):
                status, headers, body = await self.request(scope)
                self.assertEqual(expected, status)
                self.assertNotIn(b"private-source", body)
                self.assertNotIn(self.data, body)
        self.assertEqual(before, self.resolver.resolve_now.call_count)
        status, _, _ = await self.request(self.scope(path=self.url.replace("viewerA", "viewerB"), token=b"token-B"))
        self.assertEqual(409, status)
        ref_b = self.delivery.issue("viewerB", b"token-B")
        self.assertNotEqual(ref_b.media_id, self.ref.media_id)
        status, _, body = await self.request(self.scope(path=ref_b.media_url.replace("/live-tv/v1", "/internal/v1"),
                                                        token=b"token-B"))
        self.assertEqual((200, self.data), (status, body))
        status, _, body = await self.request(self.scope(method="HEAD", token=None))
        self.assertEqual((401, b""), (status, body))
        default = create_app(self.owner, self.clock, resolver=self.resolver)
        self.assertEqual(401, (await self.request(app=default))[0])
        with self.assertRaises(MediaError):
            default.app.media_delivery.issue("viewerA", b"token-A")

    async def test_rebuilt_entry_revision_expiry_and_file_change(self):
        self.assertEqual(self.ref, self.delivery.issue("viewerA", b"token-A"))
        # A seek within the same entry does not change its media ID.
        self.now += 500
        self.media = replace(self.media, timing=replace(self.timing, live_offset_ms=5500))
        self.assertEqual(self.ref, self.delivery.issue("viewerA", b"token-A"))
        self.revision = "schedule-2"
        self.assertEqual(409, (await self.request())[0])
        self.revision = "schedule-1"
        self.contexts["viewerA"] = replace(self.contexts["viewerA"], playback_revision=2)
        self.assertEqual(409, (await self.request())[0])
        self.contexts["viewerA"] = replace(self.contexts["viewerA"], playback_revision=1)
        self.media = replace(self.media, entry_index=3)
        self.assertEqual(409, (await self.request())[0])
        self.media = replace(self.media, entry_index=2)
        self.now = self.timing.valid_until_ms
        self.assertEqual(409, (await self.request())[0])
        self.now = NOW
        self.path.write_bytes(b"replacement")
        self.assertEqual(409, (await self.request())[0])
        self.contexts["viewerA"] = replace(self.contexts["viewerA"], expires_at_ms=NOW)
        self.assertEqual(401, (await self.request())[0])

    async def test_bad_sources_and_nonregular_files(self):
        for path in ["https://example.invalid/a.mp4", ":autobump:=http://example.invalid/",
                     "../escape.mp4", str(self.root / "missing.mp4"), str(self.root)]:
            with self.subTest(path=path):
                self.media = replace(self.media, path=path)
                with self.assertRaises(MediaError) as error:
                    self.delivery.issue("viewerA", b"token-A")
                self.assertEqual(503, error.exception.status)
                status, _, body = await self.request()
                self.assertEqual(503, status)
                self.assertNotIn(path.encode(), body)
        secret = self.root / "secret.json"
        secret.write_text("sensitive", encoding="utf-8")
        self.media = replace(self.media, path=str(secret))
        self.assertEqual(503, (await self.request())[0])
        self.media = replace(self.media, path=str(self.path), is_stream=True)
        self.assertEqual(503, (await self.request())[0])
        self.media = replace(self.media, is_stream=False)
        self.status = "technical_difficulty"
        self.assertEqual(503, (await self.request())[0])

    async def test_offair_pattern_and_fallback_reference_stability(self):
        image = self.root / "pattern.png"
        image.write_bytes(b"fake image bytes")
        self.status = "off_air"
        self.media = replace(self.media, path=str(image), is_fallback=True)
        ref = self.delivery.issue("viewerA", b"token-A")
        self.now += 1000
        self.media = replace(self.media, timing=replace(self.timing, entry_start_ms=self.now,
                                                       live_offset_ms=0))
        self.assertEqual(ref, self.delivery.issue("viewerA", b"token-A"))
        status, h, body = await self.request(self.scope(path=ref.media_url.replace("/live-tv/v1", "/internal/v1")))
        self.assertEqual((200, b"image/png", b"fake image bytes"), (status, h[b"content-type"], body))

    async def test_backend_restart_and_failures_do_not_leak_credentials_or_paths(self):
        import sqlite3
        restarted = create_app(self.owner, self.clock, authorize_viewer=self.authorize, resolver=self.resolver)
        self.assertEqual(409, (await self.request(app=restarted))[0])
        self.resolver.resolve_now.side_effect = sqlite3.OperationalError("private /media/secret.db")
        status, _, body = await self.request()
        self.assertEqual(503, status)
        self.assertNotIn(b"secret.db", body)
        self.resolver.resolve_now.side_effect = self.lookup

        def broken_authorizer(viewer_id, token):
            raise RuntimeError("private credential " + token.decode())
        unavailable = create_app(self.owner, self.clock, authorize_viewer=broken_authorizer, resolver=self.resolver)
        status, _, body = await self.request(app=unavailable)
        self.assertEqual(503, status)
        self.assertNotIn(b"token-A", body)

    async def test_source_replacement_between_selection_and_open(self):
        selection = self.delivery._checked("viewerA", b"token-A", self.ref.media_id)
        self.path.write_bytes(b"new version")
        with self.assertRaises(MediaError) as error:
            self.delivery._open(selection)
        self.assertEqual(409, error.exception.status)
        self.path.write_bytes(b"")
        ref = self.delivery.issue("viewerA", b"token-A")
        url = ref.media_url.replace("/live-tv/v1", "/internal/v1")
        status, headers, body = await self.request(self.scope(path=url))
        self.assertEqual((200, b"0", b""), (status, headers[b"content-length"], body))
        status, headers, body = await self.request(self.scope(path=url, extra=[(b"range", b"bytes=0-")]))
        self.assertEqual((416, b"bytes */0", b""), (status, headers[b"content-range"], body))

    @unittest.skipUnless(importlib.util.find_spec("uvicorn"), "requires installed Uvicorn")
    async def test_real_http_range_and_head(self):
        import uvicorn
        runner = self.hls_setup()
        hls = self.delivery.prepare_hls("viewerA", b"token-A", self.ref.media_id)
        hls_url = hls.media_url.replace("/live-tv/v1", "/internal/v1")
        config = uvicorn.Config(self.app, host="127.0.0.1", port=0, lifespan="on",
                                interface="asgi3", proxy_headers=False, access_log=False,
                                log_level="warning", timeout_graceful_shutdown=2)
        server = uvicorn.Server(config)
        worker = asyncio.create_task(asyncio.to_thread(server.run, sockets=[self.owner.listener]))
        try:
            deadline = time.monotonic() + 10
            while not server.started and not worker.done() and time.monotonic() < deadline:
                await asyncio.sleep(.05)
            self.assertTrue(server.started)
            def client():
                conn = http.client.HTTPConnection("127.0.0.1", self.owner.endpoint.port, timeout=5)
                headers = {"X-FS42-Internal-Token": self.owner.endpoint.token,
                           "X-FS42-Request-ID": "media-wire-test", "X-FS42-Actor": "viewer",
                           "X-FS42-Session-Token": "token-A", "Range": "bytes=5-9"}
                try:
                    conn.request("GET", self.url, headers=headers)
                    response = conn.getresponse()
                    self.assertEqual((206, "bytes 5-9/1024", self.data[5:10]),
                                     (response.status, response.getheader("Content-Range"), response.read()))
                    conn.request("HEAD", self.url, headers=headers)
                    response = conn.getresponse()
                    self.assertEqual((206, "5", b""), (response.status, response.getheader("Content-Length"), response.read()))
                    conn.request("GET", self.url, headers=dict(headers, Range="bytes=1024-"))
                    response = conn.getresponse()
                    self.assertEqual((416, "bytes */1024", b""), (response.status, response.getheader("Content-Range"), response.read()))
                    conn.request("GET", hls_url, headers=headers)
                    response = conn.getresponse()
                    self.assertEqual(200, response.status)
                    playlist = response.read().decode()
                    self.assertIn("#EXTM3U", playlist)
                    segment = next(s for s in playlist.splitlines() if s.startswith("segments/"))
                    target = hls_url.rsplit("/", 1)[0] + "/" + segment
                    conn.request("GET", target, headers=headers)
                    response = conn.getresponse()
                    self.assertEqual((206, "bytes 5-9/564", b"xxxxx"),
                                     (response.status, response.getheader("Content-Range"), response.read()))
                    conn.request("HEAD", target, headers=headers)
                    response = conn.getresponse()
                    self.assertEqual((206, "5", b""), (response.status, response.getheader("Content-Length"), response.read()))
                    self.assertEqual(1, runner.call_count)
                finally:
                    conn.close()
            await asyncio.to_thread(client)
        finally:
            server.should_exit = True
            await asyncio.wait_for(worker, 10)

    async def test_revocation_during_multichunk_stream_and_disconnect(self):
        self.path.write_bytes(b"X" * (CHUNK_BYTES * 3))
        ref = self.delivery.issue("viewerA", b"token-A")
        url = ref.media_url.replace("/live-tv/v1", "/internal/v1")
        sent = []
        def revoke(msg, queue):
            if msg["type"] == "http.response.body":
                sent.append(msg["body"])
                self.contexts.pop("viewerA", None)
        with self.assertRaisesRegex(RuntimeError, "authorization ended"):
            await self.request(self.scope(path=url), on_send=revoke)
        self.assertEqual(CHUNK_BYTES, sum(map(len, sent)))
        self.contexts["viewerA"] = ViewerMediaContext("viewerA", 7, 1, NOW + 120000)
        opened = []
        original_open = self.delivery._open
        def record_open(selected):
            h = original_open(selected)
            opened.append(h)
            return h
        sent.clear()
        def disconnect(msg, queue):
            if msg["type"] == "http.response.body":
                sent.append(msg["body"])
                queue.put_nowait({"type": "http.disconnect"})
        with patch.object(self.delivery, "_open", side_effect=record_open):
            status, _, _ = await self.request(self.scope(path=url), on_send=disconnect)
        self.assertEqual(200, status)
        self.assertEqual(CHUNK_BYTES, sum(map(len, sent)))
        self.assertTrue(opened[0].closed)


if __name__ == "__main__":
    unittest.main()
