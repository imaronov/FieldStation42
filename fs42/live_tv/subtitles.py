"""Bounded, authorized embedded text subtitle extraction and clip-relative VTT."""
from collections import OrderedDict
from dataclasses import dataclass, field
import html
import re
import threading

from .rendition import DeliveryChoice, RenditionError, ffmpeg_command, _run

MAX_BYTES = 1024 * 1024
_TIMESTAMP = re.compile(r"(?:(\d{2,9}):)?([0-5]\d):([0-5]\d)\.(\d{3})\Z")


def _ms(value):
    m = _TIMESTAMP.fullmatch(value)
    if not m:
        raise RenditionError("invalid_subtitle")
    h, minute, second, milli = (int(x or 0) for x in m.groups())
    return ((h * 60 + minute) * 60 + second) * 1000 + milli


def _stamp(ms):
    seconds, milli = divmod(ms, 1000)
    minutes, second = divmod(seconds, 60)
    hour, minute = divmod(minutes, 60)
    return f"{hour:02}:{minute:02}:{second:02}.{milli:03}"


def clip_webvtt(raw, start, end):
    """Use the media rendition's source window; strip cue settings and markup."""
    if not isinstance(raw, bytes) or len(raw) > MAX_BYTES or not 0 <= start < end:
        raise RenditionError("invalid_subtitle")
    try:
        value = raw.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
    except UnicodeError:
        raise RenditionError("invalid_subtitle") from None
    if "\x00" in value or not re.match(r"WEBVTT(?:[ \t][^\n]*)?(?:\n|$)", value):
        raise RenditionError("invalid_subtitle")
    blocks = re.split(r"\n[ \t]*\n", value.strip("\n"))
    output = ["WEBVTT"]
    if len(blocks) > 20001:
        raise RenditionError("invalid_subtitle")
    for block in blocks[1:]:
        lines = block.splitlines()
        if not lines or lines[0].split(" ", 1)[0] in {"NOTE", "STYLE", "REGION"}:
            continue
        timing = 0 if "-->" in lines[0] else 1
        if timing >= len(lines):
            raise RenditionError("invalid_subtitle")
        match = re.fullmatch(r"(\S+) +--> +(\S+)(?:[ \t].*)?", lines[timing])
        if not match:
            raise RenditionError("invalid_subtitle")
        a, b = map(_ms, match.groups())
        if b <= a:
            raise RenditionError("invalid_subtitle")
        if b <= start or a >= end:
            continue
        # Output only escaped plain cue text; no style, voice or timestamp tags.
        plain_lines = []
        for line in lines[timing + 1:]:
            plain = html.unescape(re.sub(r"<[^>\n]*>", "", line))
            # Encoded line breaks or stripped tags must not inject cue blocks.
            plain = " ".join(plain.splitlines())
            plain = "".join(c for c in plain if c == "\t" or ord(c) >= 32)
            if plain.strip():
                plain_lines.append(html.escape(plain, quote=False))
        payload = "\n".join(plain_lines)
        if payload.strip():
            output.append(f"{_stamp(max(a,start)-start)} --> {_stamp(min(b,end)-start)}\n{payload}")
    result = ("\n\n".join(output) + "\n\n").encode("utf-8")
    if len(result) > MAX_BYTES:
        raise RenditionError("invalid_subtitle")
    return result


def subtitle_command(path, handle, index):
    # Reuse the fixed file-only input and descriptor policy, without input seek.
    command, fds = ffmpeg_command(path, handle, DeliveryChoice("transcode", "text/vtt", None, None, 0, 1))
    command = command[:command.index("-i") + 2]
    return command + ["-map", f"0:{index}", "-vn", "-an", "-dn", "-map_metadata", "-1",
                      "-map_metadata:s", "-1", "-c:s", "webvtt", "-f", "webvtt", "pipe:1"], fds


def _extract(path, handle, index, check):
    command, fds = subtitle_command(path, handle, index)
    return _run(command, fds, check, max_bytes=MAX_BYTES, timeout=15)


@dataclass(frozen=True)
class SubtitleAsset:
    source_id: str
    subtitle_id: str
    valid_until_ms: int
    data: bytes = field(repr=False)


class SubtitleStore:
    """Private bounded LRU; no raw source names, independent of shared A/V bytes."""
    def __init__(self, max_entries=64, runner=None):
        if not 1 <= max_entries <= 64:
            raise ValueError("Invalid subtitle cache limit")
        self._max_entries = max_entries
        self._runner = runner or _extract
        self._lock = threading.Lock()
        self._slot = threading.BoundedSemaphore(1)
        self._items = OrderedDict()

    def produce(self, path, handle, choice, check):
        if not self._slot.acquire(blocking=False):
            raise RenditionError("subtitle_busy")
        try:
            check()
            raw = self._runner(path, handle, choice.subtitle_index, check)
            result = clip_webvtt(raw, choice.source_start_ms, choice.source_end_ms)
            check()
            return result
        finally:
            self._slot.release()

    def _prune(self, now):
        for key in tuple(self._items):
            if self._items[key].valid_until_ms <= now:
                del self._items[key]

    def put(self, viewer_id, item, now):
        with self._lock:
            self._prune(now)
            if item.valid_until_ms <= now or len(item.data) > MAX_BYTES:
                raise RenditionError("subtitle_expired")
            self._items[(viewer_id, item.subtitle_id)] = item
            while len(self._items) > self._max_entries:
                self._items.popitem(last=False)

    def get(self, viewer_id, subtitle_id, now):
        with self._lock:
            self._prune(now)
            key = (viewer_id, subtitle_id)
            item = self._items.get(key)
            if item is not None:
                self._items.move_to_end(key)
            return item
