import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import threading
import unittest
import wave
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock, patch

from fs42.live_tv.probe import (
    MediaProbeCache, ProbeError, file_identity, parse_metadata,
    _bounded_output, _ffprobe, _MAX_OUTPUT,
)


def sample():
    return {"format": {"format_name": "mov,mp4,m4a", "duration": "12.345",
                       "filename": "/private/file.mp4", "tags": {"title": "private"}},
            "streams": [
                {"index": 0, "codec_type": "video", "codec_name": "h264", "profile": "High",
                 "pix_fmt": "yuv420p", "width": 1920, "height": 1080, "duration": "12",
                 "disposition": {"default": 1}},
                {"index": 1, "codec_type": "audio", "codec_name": "aac", "channels": 2,
                 "sample_rate": "48000", "duration": "12.3"},
                {"index": 2, "codec_type": "subtitle", "codec_name": "mov_text", "duration": "40"},
                {"index": 3, "codec_type": "video", "codec_name": "mjpeg", "duration": "50",
                 "disposition": {"attached_pic": 1}},
            ]}


def normalized():
    return parse_metadata(json.dumps(sample()))


class ProbeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "sample.mp4"
        self.path.write_bytes(b"original")

    def get(self, cache, path=None):
        path = path or self.path
        with path.open("rb") as handle:
            return cache.get(path, file_identity(os.fstat(handle.fileno())), handle)

    def test_codec_container_duration_and_private_fields(self):
        result = normalized()
        self.assertEqual(("mov", "mp4", "m4a"), result.containers)
        self.assertEqual((12345, "container"), (result.duration_ms, result.duration_source))
        video, audio, subtitle, cover = result.streams
        self.assertEqual(("h264", "High", "yuv420p", 1920, 1080, True),
                         (video.codec, video.profile, video.pixel_format, video.width, video.height, video.default))
        self.assertEqual(("aac", 48000, 2), (audio.codec, audio.sample_rate, audio.channels))
        self.assertEqual(("subtitle", "mov_text"), (subtitle.kind, subtitle.codec))
        self.assertTrue(cover.attached_picture)
        self.assertNotIn("private", repr(result))

    def test_missing_and_invalid_duration(self):
        for value in ("N/A", "nan", "inf", "-1", None):
            doc = sample()
            doc["format"]["duration"] = value
            result = parse_metadata(json.dumps(doc))
            self.assertEqual((12300, "stream"), (result.duration_ms, result.duration_source))
        doc["streams"] = [{"index": 0, "codec_type": "video", "codec_name": "png"}]
        result = parse_metadata(json.dumps(doc))
        self.assertEqual((None, None), (result.duration_ms, result.duration_source))

    def test_invalid_metadata(self):
        for raw in ("not json", "{}", '{"format":{},"streams":[]}', "[]", b"x" * (_MAX_OUTPUT + 1)):
            with self.assertRaisesRegex(ProbeError, "invalid_metadata"):
                parse_metadata(raw)
        doc = sample()
        doc["streams"][1]["index"] = 0
        with self.assertRaises(ProbeError):
            parse_metadata(json.dumps(doc))

    def test_cache_hit_identity_invalidation_and_lru(self):
        runner = Mock(return_value=normalized())
        cache = MediaProbeCache(max_entries=1, runner=runner)
        first = self.get(cache)
        self.assertIs(first, self.get(cache))
        self.assertEqual(1, runner.call_count)
        self.path.write_bytes(b"updated length")
        self.get(cache)
        self.assertEqual(2, runner.call_count)
        other = self.path.with_name("other.mp4")
        other.write_bytes(b"updated length")
        self.get(cache, other)
        self.get(cache)
        self.assertEqual(4, runner.call_count)

    def test_changed_during_probe_not_cached(self):
        def change(path, handle):
            path.write_bytes(b"new longer contents")
            return normalized()
        runner = Mock(side_effect=change)
        cache = MediaProbeCache(runner=runner)
        with self.assertRaisesRegex(ProbeError, "source_changed"):
            self.get(cache)
        runner.side_effect = None
        runner.return_value = normalized()
        self.get(cache)
        self.assertEqual(2, runner.call_count)

    def test_old_identity_cannot_hit_cache(self):
        cache = MediaProbeCache(runner=Mock(return_value=normalized()))
        with self.path.open("rb") as handle:
            identity = file_identity(os.fstat(handle.fileno()))
            cache.get(self.path, identity, handle)
            self.path.write_bytes(b"new bytes")
            with self.assertRaisesRegex(ProbeError, "source_changed"):
                cache.get(self.path, identity, handle)

    def test_failure_retry_ttl(self):
        now = [0]
        runner = Mock(side_effect=ProbeError("probe_failed"))
        cache = MediaProbeCache(runner=runner, monotonic=lambda: now[0])
        for _ in range(2):
            with self.assertRaisesRegex(ProbeError, "probe_failed"):
                self.get(cache)
        self.assertEqual(1, runner.call_count)
        now[0] = 6
        runner.side_effect = None
        runner.return_value = normalized()
        self.get(cache)
        self.assertEqual(2, runner.call_count)

    def test_concurrent_same_file_and_distinct_limit(self):
        entered, release = threading.Event(), threading.Event()
        def probe(path, handle):
            entered.set()
            self.assertTrue(release.wait(5))
            return normalized()
        runner = Mock(side_effect=probe)
        cache = MediaProbeCache(runner=runner, max_inflight=1)
        other = self.path.with_name("other.mp4")
        other.write_bytes(b"other")
        with ThreadPoolExecutor(max_workers=2) as executor:
            first = executor.submit(self.get, cache)
            try:
                self.assertTrue(entered.wait(5))
                second = executor.submit(self.get, cache)
                with self.assertRaisesRegex(ProbeError, "probe_busy"):
                    self.get(cache, other)
            finally:
                release.set()
            self.assertIs(first.result(5), second.result(5))
        self.assertEqual(1, runner.call_count)

    def test_ffprobe_invocation(self):
        with self.path.open("rb") as handle, patch("fs42.live_tv.probe._bounded_output",
                                                  return_value=json.dumps(sample()).encode()) as run:
            self.assertEqual(normalized(), _ffprobe(self.path, handle))
            command, timeout, fds = run.call_args.args
        self.assertEqual("ffprobe", command[0])
        self.assertEqual("file", command[command.index("-protocol_whitelist") + 1])
        self.assertNotIn("concat", command[command.index("-format_whitelist") + 1])
        self.assertNotIn("hls", command[command.index("-format_whitelist") + 1])
        self.assertLessEqual(timeout, 15)
        image = self.path.with_suffix(".png")
        image.write_bytes(b"image")
        with image.open("rb") as handle, patch("fs42.live_tv.probe._bounded_output",
                                               return_value=json.dumps(sample()).encode()) as run:
            _ffprobe(image, handle)
            command = run.call_args.args[0]
            self.assertEqual("png_pipe", command[command.index("-f") + 1])

    def test_subprocess_success_overflow_timeout_and_missing_executable(self):
        self.assertEqual(b"ok", _bounded_output([sys.executable, "-c", "print('ok',end='')"], 5))
        with self.assertRaisesRegex(ProbeError, "probe_failed"):
            _bounded_output([sys.executable, "-c", f"print('x'*{_MAX_OUTPUT + 1})"], 5)
        with self.assertRaisesRegex(ProbeError, "probe_timeout"):
            _bounded_output([sys.executable, "-c", "import time;time.sleep(10)"], .2)
        with self.assertRaisesRegex(ProbeError, "probe_unavailable"):
            _bounded_output(["fs42-nonexistent-ffprobe-executable"], 1)

    @unittest.skipUnless(shutil.which("ffprobe"), "FFprobe not installed on test host")
    def test_real_wav_probe(self):
        path = self.path.with_suffix(".wav")
        with wave.open(str(path), "wb") as audio:
            audio.setnchannels(1)
            audio.setsampwidth(2)
            audio.setframerate(8000)
            audio.writeframes(b"\0\0" * 8000)
        result = self.get(MediaProbeCache(), path)
        self.assertIn("wav", result.containers)
        self.assertEqual(1000, result.duration_ms)
        self.assertEqual("pcm_s16le", result.streams[0].codec)


if __name__ == "__main__":
    unittest.main()
