"""Delivery decisions, bounded producer and authorization integration."""

from dataclasses import replace
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock
import wave

from fs42.live_tv.probe import parse_metadata, MediaProbeCache, file_identity
from fs42.live_tv.rendition import (
    choose_delivery, ffmpeg_command, render, _run, _valid_mp4, RenditionError,
    RenditionStore, DeliveryChoice, DeliveryReference, PreparedRendition,
)


def metadata(container="mov,mp4,m4a", duration="120", video="h264", audio="aac", extra=()):
    streams = []
    if video:
        streams.append({"index": 0, "codec_type": "video", "codec_name": video, "profile": "High",
                        "pix_fmt": "yuv420p", "width": 1280, "height": 720, "disposition": {"default": 1}})
    if audio:
        streams.append({"index": 1, "codec_type": "audio", "codec_name": audio, "profile": "LC",
                        "channels": 2, "sample_rate": "48000", "disposition": {"default": 1}})
    streams.extend(extra)
    return parse_metadata(json.dumps({"format": {"format_name": container, "duration": duration},
                                     "streams": streams}))


def mp4_data(payload=b"rendition-data"):
    def box(kind, value=b""):
        return (8 + len(value)).to_bytes(4, "big") + kind + value
    return box(b"ftyp") + box(b"moov") + box(b"moof") + box(b"mdat", payload)


class ChoiceTests(unittest.TestCase):
    def choice(self, meta=None, ext=".mp4", mime="video/mp4", start=0, end=120000, seek=5000):
        return choose_delivery(meta or metadata(), ext, mime, start, end, seek)

    def test_direct_remux_transcode(self):
        self.assertEqual("direct", self.choice().mode)
        self.assertEqual("remux", self.choice(metadata("matroska,webm"), ".mkv").mode)
        self.assertEqual("transcode", self.choice(metadata(video="hevc")).mode)
        self.assertEqual("transcode", self.choice(metadata(audio="ac3")).mode)
        self.assertEqual("transcode", self.choice(metadata(duration=None)).mode)
        self.assertEqual("transcode", self.choice(start=3000).mode)
        self.assertEqual("transcode", self.choice(end=80000).mode)
        self.assertEqual("remux", self.choice(metadata(extra=[{"index": 7, "codec_type": "subtitle",
                                                               "codec_name": "ass"}])).mode)
        self.assertEqual("remux", self.choice(metadata(), ".mov", "video/quicktime").mode)

    def test_audio_only_and_still(self):
        self.assertEqual("direct", self.choice(metadata("mp3", video=None, audio="mp3"),
                                              ".mp3", "audio/mpeg").mode)
        audio = self.choice(metadata("wav", video=None, audio="pcm_s16le"), ".wav", "audio/wav")
        self.assertEqual(("transcode", None, 1, "audio/mp4"), (audio.mode, audio.video_index, audio.audio_index, audio.mime))
        pic = self.choice(metadata("png_pipe", duration=None, video="png", audio=None),
                          ".png", "image/png")
        self.assertEqual("direct", pic.mode)
        with self.assertRaises(RenditionError):
            self.choice(metadata("gif", video="gif", audio=None), ".gif", "image/gif")

    def test_no_playable_stream_and_expired_source(self):
        with self.assertRaisesRegex(RenditionError, "source_ended"):
            self.choice(metadata(duration="1"))
        with self.assertRaisesRegex(RenditionError, "invalid_interval"):
            self.choice(start=8000)
        with self.assertRaisesRegex(RenditionError, "no_playable_stream"):
            self.choice(metadata(video=None, audio=None, extra=[{"index": 2, "codec_type": "subtitle"}]))

    def test_default_stream_selected_and_cover_art_excluded(self):
        rows = [{"index": 5, "codec_type": "video", "codec_name": "png",
                 "disposition": {"attached_pic": 1, "default": 1}},
                {"index": 8, "codec_type": "audio", "codec_name": "aac", "profile": "LC",
                 "channels": 2, "sample_rate": "48000"}]
        c = self.choice(metadata(video=None, extra=rows))
        self.assertEqual(("remux", None, 1), (c.mode, c.video_index, c.audio_index))


class RenderTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.source = Path(tmp.name) / "source.mkv"
        self.source.write_bytes(b"fixture")

    def test_command_uses_fixed_maps_and_accurate_clip(self):
        c = DeliveryChoice("transcode", "video/mp4", 3, 4, 1234, 6789)
        with self.source.open("rb") as handle:
            command, fds = ffmpeg_command(self.source, handle, c)
        self.assertEqual("file", command[command.index("-protocol_whitelist") + 1])
        self.assertNotIn("concat", command[command.index("-format_whitelist") + 1])
        self.assertEqual("1.234", command[command.index("-ss") + 1])
        self.assertEqual("5.555", command[command.index("-t") + 1])
        self.assertLess(command.index("-ss"), command.index("-i"))
        self.assertIn("-accurate_seek", command)
        self.assertIn("0:3", command)
        self.assertIn("0:4", command)
        self.assertIn("libx264", command)
        self.assertIn("aac", command)
        self.assertEqual("pipe:1", command[-1])
        with self.source.open("rb") as handle:
            command, _ = ffmpeg_command(self.source, handle,
                                        replace(c, mode="remux", source_start_ms=0))
            self.assertIn("copy", command)
            self.assertNotIn("-ss", command)
            self.assertNotIn("-t", command)
            with self.assertRaises(RenditionError):
                ffmpeg_command(self.source, handle, replace(c, mode="remux"))

    def test_bounded_subprocess(self):
        check = Mock()
        self.assertEqual(b"ok", _run([sys.executable, "-c", "print('ok',end='')"], (), check, timeout=5))
        with self.assertRaisesRegex(RenditionError, "render_failed"):
            _run([sys.executable, "-c", "print('x'*4096)"], (), check, max_bytes=128, timeout=5)
        with self.assertRaisesRegex(RenditionError, "render_timeout"):
            _run([sys.executable, "-c", "import time;time.sleep(10)"], (), check, timeout=.1)
        with self.assertRaisesRegex(RenditionError, "render_unavailable"):
            _run(["fs42-ffmpeg-nonexistent"], (), check, timeout=.1)
        with self.assertRaisesRegex(RuntimeError, "revoked"):
            _run([sys.executable, "-c", "import time;time.sleep(10)"], (),
                 Mock(side_effect=RuntimeError("revoked")), timeout=5)

    def test_mp4_validation(self):
        self.assertTrue(_valid_mp4(mp4_data()))
        self.assertFalse(_valid_mp4(mp4_data()[:-1]))
        self.assertFalse(_valid_mp4(mp4_data(b"")))
        self.assertFalse(_valid_mp4(b"not a media file"))

    def test_store_expiry_and_eviction(self):
        data = mp4_data()
        store = RenditionStore(max_bytes=len(data)*2, max_entries=2)
        def entry(i, expires=100):
            ref = DeliveryReference(str(i), "/media/"+str(i), expires, "remux",
                                    "video/mp4", 0, 10, 0, 0)
            return PreparedRendition("source", ref, data)
        store.put("A", entry(1), 0)
        self.assertIsNone(store.get("B", "1", 0))
        store.put("A", entry(2), 0)
        store.put("A", entry(3), 0)
        self.assertIsNone(store.get("A", "1", 0))
        self.assertIsNotNone(store.get("A", "2", 0))
        self.assertIsNone(store.get("A", "2", 100))

    def test_busy_render_releases_slot(self):
        entered, finish = threading.Event(), threading.Event()
        def runner(*args):
            entered.set()
            finish.wait(3)
            return mp4_data()
        store = RenditionStore(runner=runner)
        check = Mock()
        results = []
        choice = DeliveryChoice("transcode", "video/mp4", 0, 1, 0, 1000)
        def work():
            with self.source.open("rb") as handle:
                results.append(store.produce(self.source, handle, choice, check))
        worker = threading.Thread(target=work)
        worker.start()
        try:
            self.assertTrue(entered.wait(3))
            with self.source.open("rb") as handle, self.assertRaisesRegex(RenditionError, "render_busy"):
                store.produce(self.source, handle, replace(choice, source_end_ms=2000), check)
        finally:
            finish.set()
            worker.join(5)
        self.assertEqual([mp4_data()], results)
        work()
        self.assertEqual(2, len(results))

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg/FFprobe not installed")
    def test_real_audio_transcode_and_remux(self):
        wav = self.source.with_suffix(".wav")
        with wave.open(str(wav), "wb") as handle:
            handle.setnchannels(1)
            handle.setsampwidth(2)
            handle.setframerate(8000)
            handle.writeframes(b"\0\0"*16000)
        with wav.open("rb") as handle:
            meta = MediaProbeCache().get(wav, file_identity(os.fstat(handle.fileno())), handle)
            choice = choose_delivery(meta, ".wav", "audio/wav", 500, 1500, 500)
            data = render(wav, handle, choice, lambda: None)
        result = self.source.with_suffix(".m4a")
        result.write_bytes(data)
        with result.open("rb") as handle:
            meta = MediaProbeCache().get(result, file_identity(os.fstat(handle.fileno())), handle)
        self.assertEqual("aac", meta.streams[0].codec)
        self.assertLessEqual(abs(meta.duration_ms - 1000), 100)
        # A Matroska AAC source exercises the actual copy path.
        mkv = self.source.with_name("audio.mkv")
        subprocess.run(["ffmpeg", "-v", "error", "-i", str(wav), "-c:a", "aac",
                        "-ar", "48000", str(mkv)], check=True)
        with mkv.open("rb") as handle:
            meta = MediaProbeCache().get(mkv, file_identity(os.fstat(handle.fileno())), handle)
            choice = choose_delivery(meta, ".mkv", "audio/x-matroska", 0, 3000, 0)
            self.assertEqual("remux", choice.mode)
            self.assertTrue(_valid_mp4(render(mkv, handle, choice, lambda: None)))


if __name__ == "__main__":
    unittest.main()
