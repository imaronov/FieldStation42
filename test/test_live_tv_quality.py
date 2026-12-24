"""Quality caps, encoder profiles and compatible audio."""

from dataclasses import replace
from pathlib import Path
import tempfile
import unittest

from fs42.live_tv.quality import resolve_quality
from fs42.live_tv.rendition import choose_delivery, ffmpeg_command, RenditionError
from fs42.live_tv.hls import segment_key, segment_command
from test.test_live_tv_rendition import metadata
from test.test_live_tv_hls import plan_fixture


class QualityTests(unittest.TestCase):
    def choice(self, meta=None, **options):
        return choose_delivery(meta or metadata(), ".mp4", "video/mp4", 0, 120000, 5000, **options)

    def test_auto_and_explicit_quality_ceiling(self):
        self.assertEqual("720p", self.choice().quality.name)
        self.assertEqual("direct", self.choice().mode)
        low = self.choice(quality="480p")
        self.assertEqual(("transcode", "480p", 854, 480), (low.mode, low.quality.name, low.quality.width, low.quality.height))
        self.assertEqual("720p", self.choice(quality="2160p", max_resolution="720p").quality.name)
        self.assertEqual("480p", self.choice(quality="original", max_resolution="original", viewer_max="480p").quality.name)
        self.assertIsNone(self.choice(quality="original", max_resolution="original").quality.width)
        for invalid in ("4K", "480", "-vf scale=1:1", None):
            with self.assertRaisesRegex(RenditionError, "invalid_quality"):
                self.choice(quality=invalid)

    def test_high_resolution_and_no_upscale(self):
        meta = metadata()
        video = replace(meta.streams[0], width=3840, height=2160)
        meta = replace(meta, streams=(video, meta.streams[1]))
        self.assertEqual("transcode", self.choice(meta).mode)
        self.assertEqual("direct", self.choice(meta, quality="2160p", max_resolution="2160p").mode)
        self.assertEqual("direct", self.choice(quality="2160p", max_resolution="2160p").mode)
        self.assertEqual("original", self.choice(meta, quality="original", max_resolution="original").quality.name)

    def test_compatible_audio_without_track_switch(self):
        meta = metadata(audio="ac3", extra=[{"index": 5, "codec_type": "audio",
                                              "codec_name": "aac", "profile": "LC",
                                              "channels": 2, "sample_rate": 48000}])
        c = self.choice(meta)
        self.assertEqual(("transcode", 1), (c.mode, c.audio_index))
        multichannel = replace(meta.streams[1], codec="aac", profile="LC", channels=6)
        c = self.choice(replace(meta, streams=(meta.streams[0], multichannel)))
        self.assertEqual("transcode", c.mode)
        c = self.choice(audio_only=True)
        self.assertEqual(("remux", None, 1, "audio/mp4"), (c.mode, c.video_index, c.audio_index, c.mime))
        with self.assertRaisesRegex(RenditionError, "no_compatible_audio"):
            self.choice(metadata(audio=None), audio_only=True)

    def test_encoding_quality_and_audio_normalization(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d)/"test.mp4"
            path.write_bytes(b"fixture")
            c = self.choice(metadata(audio="ac3"), quality="480p", max_bitrate_kbps=1000)
            with path.open("rb") as handle:
                cmd, _ = ffmpeg_command(path, handle, c)
            self.assertIn("min(854,iw)", cmd[cmd.index("-vf")+1])
            self.assertIn("min(480,ih)", cmd[cmd.index("-vf")+1])
            self.assertEqual("872k", cmd[cmd.index("-maxrate")+1])
            self.assertEqual("128k", cmd[cmd.index("-b:a")+1])
            self.assertEqual("aac_low", cmd[cmd.index("-profile:a")+1])
            self.assertEqual("2", cmd[cmd.index("-ac")+1])
            self.assertEqual("48000", cmd[cmd.index("-ar")+1])
            c = self.choice(metadata(audio="ac3"), audio_only=True, max_bitrate_kbps=96)
            with path.open("rb") as handle:
                cmd, _ = ffmpeg_command(path, handle, c)
            self.assertNotIn("-c:v", cmd)
            self.assertEqual("96k", cmd[cmd.index("-b:a")+1])
            c = self.choice(metadata(audio="ac3"), quality="original", max_resolution="original")
            with path.open("rb") as handle:
                cmd, _ = ffmpeg_command(path, handle, c)
            self.assertIn("trunc(iw/2)", cmd[cmd.index("-vf")+1])

    def test_hls_quality_cache_key_and_encoder(self):
        lo = resolve_quality("480p", "1080p", "original")
        hi = resolve_quality("720p", "1080p", "original")
        a = replace(plan_fixture(), quality=lo)
        b = replace(plan_fixture("other"), quality=hi)
        path = Path("source.mp4")
        self.assertNotEqual(segment_key(path, (1,), a, a.segments[0]),
                            segment_key(path, (1,), b, b.segments[0]))
        c = replace(b, quality=lo)
        self.assertEqual(segment_key(path, (1,), a, a.segments[0]),
                         segment_key(path, (1,), c, c.segments[0]))
        with tempfile.TemporaryDirectory() as d:
            source = Path(d)/"source.mp4"
            source.write_bytes(b"source")
            with source.open("rb") as handle:
                cmd, _ = segment_command(source, handle, b, b.segments[0])
            self.assertIn("min(1280,iw)", cmd[cmd.index("-vf")+1])
            self.assertEqual("2500k", cmd[cmd.index("-maxrate")+1])


if __name__ == "__main__":
    unittest.main()
