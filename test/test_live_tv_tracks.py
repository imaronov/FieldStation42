import unittest
from pathlib import Path
import tempfile
import shutil
import subprocess
from fs42.live_tv.subtitles import clip_webvtt, SubtitleStore, SubtitleAsset, subtitle_command
from fs42.live_tv.rendition import RenditionError
from test.test_live_tv_rendition import metadata
from fs42.live_tv.probe import available_tracks

class TrackTests(unittest.TestCase):
    def test_clip_and_escape(self):
        raw = b"WEBVTT\n\n00:00.000 --> 00:01.000\nbefore\n\n00:01.000 --> 00:04.000 align:start\n<b>&lt;script&gt;</b>\n\n00:04.000 --> 00:07.000\nafter\n"
        self.assertEqual(b"WEBVTT\n\n00:00:00.000 --> 00:00:02.000\n&lt;script&gt;\n\n",
                         clip_webvtt(raw, 2000, 4000))
        for raw in [b"bad", b"WEBVTT\n\n00:99.000 --> 01:00.000\nbad", b"WEBVTT\n\n00:01.000 --> 00:00.000\nbad", b"WEBVTT\n\n\xff"]:
            with self.assertRaises(RenditionError):
                clip_webvtt(raw, 0, 1000)
        self.assertEqual(b"WEBVTT\n\n", clip_webvtt(b"WEBVTT\n\n", 0, 1000))

    def test_fixed_command_and_cue_injection(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "media.mkv"
            path.write_bytes(b"test")
            with path.open("rb") as handle:
                command, _ = subtitle_command(path, handle, 4)
            self.assertEqual("file", command[command.index("-protocol_whitelist") + 1])
            self.assertEqual("0:4", command[command.index("-map") + 1])
            self.assertNotIn("-ss", command)
            self.assertEqual(["-f", "webvtt", "pipe:1"], command[-3:])
        raw = b"WEBVTT\n\n00:01.000 --> 00:02.000\nHello&#10;&#10;00:00.000 --&gt; 00:01.000\n<i></i>\nworld"
        out = clip_webvtt(raw, 0, 3000)
        self.assertEqual(1, out.count(b" --> "))
        self.assertIn(b"Hello  00:00.000 --&gt; 00:01.000\nworld", out)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg/FFprobe unavailable")
    def test_real_embedded_text_extraction(self):
        from fs42.live_tv.probe import MediaProbeCache, file_identity
        from fs42.live_tv.rendition import choose_delivery
        import os
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "media.mkv"
            srt = Path(tmp) / "sample.srt"
            srt.write_text("1\n00:00:00,500 --> 00:00:02,500\nSample caption\n", encoding="utf-8")
            subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                            "sine=frequency=440:duration=3", "-i", str(srt),
                            "-map", "0:a", "-map", "1:s", "-c:a", "aac", "-c:s", "srt",
                            str(path)], check=True, timeout=15)
            with path.open("rb") as handle:
                meta = MediaProbeCache().get(path, file_identity(os.fstat(handle.fileno())), handle)
                index = next(t.index for t in available_tracks(meta) if t.kind == "subtitle")
                choice = choose_delivery(meta, ".mkv", "video/x-matroska", 1000, 2000, 1500,
                                         subtitle_track=index)
                data = SubtitleStore().produce(path, handle, choice, lambda: None)
            self.assertIn(b"00:00:00.000 --> 00:00:01.000\nSample caption", data)

    def test_cache_bounds(self):
        store = SubtitleStore(max_entries=1)
        store.put("a", SubtitleAsset("source", "id", 10, b"WEBVTT\n\n"), 0)
        self.assertIsNone(store.get("b", "id", 0))
        store.put("b", SubtitleAsset("source", "id", 20, b"WEBVTT\n\n"), 0)
        self.assertIsNone(store.get("a", "id", 0))
        self.assertIsNotNone(store.get("b", "id", 19))
        self.assertIsNone(store.get("b", "id", 20))

    def test_language_sanitized(self):
        meta = metadata(extra=[{"index": 9, "codec_type": "subtitle", "codec_name": "ass",
                                "tags": {"language": "<script>", "title": "private"}}])
        track = available_tracks(meta)[-1]
        self.assertIsNone(track.language)
        self.assertTrue(track.selectable)

if __name__ == "__main__":
    unittest.main()
