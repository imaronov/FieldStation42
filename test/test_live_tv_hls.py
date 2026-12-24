"""Schedule-scoped HLS, segment generation and sharing."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import shutil
import tempfile
import threading
import unittest
import wave
from unittest.mock import Mock

from fs42.live_tv.hls import (
    HLSReference, HLSStore, make_plan, segment_key, segment_command,
    valid_ts, render_segment,
)
from fs42.live_tv.probe import file_identity
from fs42.live_tv.rendition import RenditionError


def digest(value):
    return hashlib.sha256(json.dumps(value).encode()).hexdigest()


def ts_data(tag=b"x"):
    return (b"\x47" + tag * 187) * 3


def plan_fixture(media_id="playlist-a", start=15000, end=28000, video=0, audio=1):
    ref = HLSReference(media_id, "/hls/" + media_id + "/index.m3u8",
                       1760000013000, start, end, 1760000000000, 0)
    return make_plan("source-" + media_id, ref, video, audio, digest)


class HLSTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "video.mp4"
        self.path.write_bytes(b"source")
        self.identity = file_identity(self.path.stat())

    def test_playlist_boundaries_and_opaque_relative_paths(self):
        plan = plan_fixture()
        self.assertEqual([(15000, 21000), (21000, 27000), (27000, 28000)],
                         [(s.start_ms, s.end_ms) for s in plan.segments])
        text = plan.playlist().decode()
        self.assertTrue(text.startswith("#EXTM3U\n"))
        self.assertIn("#EXT-X-TARGETDURATION:6\n", text)
        self.assertIn("#EXT-X-PLAYLIST-TYPE:VOD\n", text)
        self.assertEqual(2, text.count("#EXT-X-DISCONTINUITY\n"))
        self.assertEqual(2, text.count("#EXTINF:6.000,"))
        self.assertIn("#EXTINF:1.000,", text)
        self.assertIn("#EXT-X-PROGRAM-DATE-TIME:2025-10-09", text)
        self.assertEqual(["segments/" + s.segment_id for s in plan.segments],
                         [line for line in text.splitlines() if not line.startswith("#")])
        self.assertTrue(text.endswith("#EXT-X-ENDLIST\n"))
        self.assertNotIn("source-", text)
        with self.assertRaises(RenditionError):
            plan_fixture(end=15000)
        with self.assertRaises(RenditionError):
            plan_fixture(end=10**9)

    def test_fixed_command_and_short_tail(self):
        plan = plan_fixture()
        with self.path.open("rb") as handle:
            command, fds = segment_command(self.path, handle, plan, plan.segments[-1])
        self.assertEqual("27.000", command[command.index("-ss")+1])
        self.assertEqual("1.000", command[command.index("-t")+1])
        self.assertIn("-accurate_seek", command)
        self.assertIn("libx264", command)
        self.assertIn("aac", command)
        self.assertIn("0:0", command)
        self.assertIn("0:1", command)
        self.assertEqual(["-f", "mpegts", "pipe:1"], command[-3:])
        self.assertEqual("file", command[command.index("-protocol_whitelist")+1])
        self.assertNotIn("-movflags", command)
        self.assertTrue(valid_ts(ts_data()))
        self.assertFalse(valid_ts(ts_data()[:-1]))

    def test_shared_cache_isolated_plan_and_file_versions(self):
        runner = Mock(return_value=ts_data())
        store = HLSStore(runner=runner)
        a, b = plan_fixture(), plan_fixture("playlist-b")
        self.assertNotEqual(a.segments[0].segment_id, b.segments[0].segment_id)
        self.assertEqual(segment_key(self.path, self.identity, a, a.segments[0]),
                         segment_key(self.path, self.identity, b, b.segments[0]))
        store.put_plan("A", a, 1760000000000)
        store.put_plan("B", b, 1760000000000)
        self.assertIsNone(store.plan("B", a.ref.media_id, 1760000000000))
        self.assertIsNone(store.plan("A", a.ref.media_id, a.ref.valid_until_ms))
        with self.path.open("rb") as handle:
            first = store.get_segment(self.path, self.identity, handle, a, a.segments[0], Mock())
            second = store.get_segment(self.path, self.identity, handle, b, b.segments[0], Mock())
            self.assertIs(first, second)
            self.assertEqual(1, runner.call_count)
            shifted = plan_fixture(start=15001)
            store.get_segment(self.path, self.identity, handle, shifted, shifted.segments[0], Mock())
            different = plan_fixture(audio=2)
            store.get_segment(self.path, self.identity, handle, different, different.segments[0], Mock())
            store.get_segment(self.path, self.identity + (1,), handle, a, a.segments[0], Mock())
            self.assertEqual(4, runner.call_count)

    def test_cache_capacity_failure_and_authorization(self):
        store = HLSStore(max_segments=1, runner=Mock(return_value=ts_data()))
        plan = plan_fixture()
        with self.path.open("rb") as handle:
            for i in (0, 1, 0):
                store.get_segment(self.path, self.identity, handle, plan, plan.segments[i], Mock())
            self.assertEqual(3, store.runner.call_count)
            with self.assertRaisesRegex(RuntimeError, "revoked"):
                store.get_segment(self.path, self.identity, handle, plan, plan.segments[0],
                                  Mock(side_effect=RuntimeError("revoked")))
            self.assertEqual(3, store.runner.call_count)
            store.runner.return_value = b"invalid"
            with self.assertRaises(RenditionError):
                store.get_segment(self.path, self.identity, handle, plan, plan.segments[1], Mock())
            store.runner.return_value = ts_data()
            store.get_segment(self.path, self.identity, handle, plan, plan.segments[1], Mock())
            self.assertEqual(5, store.runner.call_count)

    def test_concurrent_same_key_coalesces_and_busy_distinct_key(self):
        entered, release = threading.Event(), threading.Event()
        def runner(*args):
            entered.set()
            self.assertTrue(release.wait(5))
            return ts_data()
        store = HLSStore(max_inflight=1, runner=Mock(side_effect=runner))
        a, b = plan_fixture(), plan_fixture("playlist-b")
        def get(plan, i):
            with self.path.open("rb") as handle:
                return store.get_segment(self.path, self.identity, handle, plan, plan.segments[i], Mock())
        with ThreadPoolExecutor(max_workers=2) as executor:
            x = executor.submit(get, a, 0)
            try:
                self.assertTrue(entered.wait(5))
                y = executor.submit(get, b, 0)
                with self.assertRaisesRegex(RenditionError, "segment_busy"):
                    get(b, 1)
            finally:
                release.set()
            self.assertIs(x.result(5), y.result(5))
        self.assertEqual(1, store.runner.call_count)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg/FFprobe not installed")
    def test_real_audio_segment(self):
        source = self.path.with_suffix(".wav")
        with wave.open(str(source), "wb") as audio:
            audio.setnchannels(1)
            audio.setsampwidth(2)
            audio.setframerate(8000)
            audio.writeframes(b"\0\0"*16000)
        plan = plan_fixture(start=500, end=1500, video=None, audio=0)
        with source.open("rb") as handle:
            data = render_segment(source, handle, plan, plan.segments[0], lambda: None)
        self.assertTrue(valid_ts(data))


if __name__ == "__main__":
    unittest.main()
