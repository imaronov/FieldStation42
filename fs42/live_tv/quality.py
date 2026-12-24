"""Server-controlled quality presets; no arbitrary encoder arguments."""

from dataclasses import dataclass

RESOLUTIONS = ("480p", "720p", "1080p", "1440p", "2160p", "original")
QUALITY_CHOICES = ("auto",) + RESOLUTIONS
_PRESETS = {
    "480p": (854, 480, 1200),
    "720p": (1280, 720, 2500),
    "1080p": (1920, 1080, 4000),
    "1440p": (2560, 1440, 7000),
    "2160p": (3840, 2160, 12000),
    "original": (None, None, 12000),
}


@dataclass(frozen=True)
class QualityProfile:
    name: str = "1080p"
    width: int | None = 1920
    height: int | None = 1080
    video_kbps: int = 4000
    audio_kbps: int = 128

    def permits(self, width, height):
        return (type(width) is int and type(height) is int and width > 0 and height > 0
                and (self.width is None or (width <= self.width and height <= self.height)))

    def cache_key(self, video, audio):
        return ((self.width, self.height, self.video_kbps) if video is not None else None,
                self.audio_kbps if audio is not None else None)


def resolve_quality(requested, global_max, viewer_max, width=None, height=None,
                    max_bitrate_kbps=8000, has_video=True, has_audio=True):
    """Auto selects the smallest source-fitting tier within both ceilings.

    Bitrate is an encoding target, not a transport or aggregate bandwidth cap.
    """
    if (requested not in QUALITY_CHOICES or global_max not in RESOLUTIONS
            or viewer_max not in RESOLUTIONS or type(max_bitrate_kbps) is not int
            or max_bitrate_kbps < 1):
        raise ValueError("Invalid quality settings")
    cap = min(RESOLUTIONS.index(global_max), RESOLUTIONS.index(viewer_max))
    if requested == "auto":
        if type(width) is int and type(height) is int and width > 0 and height > 0:
            source = next((i for i, name in enumerate(RESOLUTIONS[:-1])
                           if width <= _PRESETS[name][0] and height <= _PRESETS[name][1]),
                          len(RESOLUTIONS)-1)
            cap = min(cap, source)
    else:
        cap = min(cap, RESOLUTIONS.index(requested))
    name = RESOLUTIONS[cap]
    w, h, rate = _PRESETS[name]
    # Reserve part of the configured encoding budget for compatible AAC.
    # Extremely low budgets may be impossible; the renderer rejects them.
    audio = min(128, max_bitrate_kbps if not has_video else max_bitrate_kbps // 4) if has_audio else 0
    video = min(rate, max_bitrate_kbps - audio) if has_video else 0
    return QualityProfile(name, w, h, video, audio)
