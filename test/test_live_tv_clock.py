"""Clock conversion tests, independent of project dependencies or OS timezone."""

import io
import struct
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock
from zoneinfo import ZoneInfo

from fs42.live_tv.clock import ServerClock


def epoch_ns(year, month, day, hour, minute, second=0):
    return int(datetime(year, month, day, hour, minute, second,
                        tzinfo=timezone.utc).timestamp()) * 1_000_000_000


def sample_timezone():
    """Synthetic US-style 2026 TZif; no host tzdata or TZ mutation needed."""
    transitions = (epoch_ns(2026, 3, 8, 7, 0) // 1_000_000_000,
                   epoch_ns(2026, 11, 1, 6, 0) // 1_000_000_000)
    labels = b"EST" + bytes([0]) + b"EDT" + bytes([0])
    header = b"TZif" + bytes(16) + struct.pack(">6i", 0, 0, 0, 2, 2, len(labels))
    data = struct.pack(">2i", *transitions) + bytes([1, 0])
    data += struct.pack(">iBBiBB", -18000, 0, 0, -14400, 1, 4) + labels
    return ZoneInfo.from_file(io.BytesIO(header + data), key="Test/Eastern")


class ServerClockTests(unittest.TestCase):
    def test_one_sample_utc_epoch_and_local_time_are_consistent(self):
        source = Mock(return_value=epoch_ns(2026, 12, 22, 15, 0) + 123_999_999)
        clock = ServerClock(source, timezone(timedelta(hours=-5)))
        reading = clock.now()
        source.assert_called_once_with()
        self.assertEqual(source.return_value // 1_000_000, reading.server_time_ms)
        self.assertEqual(datetime(2026, 12, 22, 10, 0, 0, 123000), reading.schedule_time)
        self.assertIsNone(reading.schedule_time.tzinfo)

    def test_default_uses_host_local_conversion(self):
        ns = epoch_ns(2026, 12, 22, 15, 0) + 999_999_999
        reading = ServerClock(lambda: ns).now()
        seconds, ms = divmod(reading.server_time_ms, 1000)
        self.assertEqual(datetime.fromtimestamp(seconds).replace(microsecond=ms * 1000),
                         reading.schedule_time)

    def test_spring_forward_skips_nonexistent_wall_hour(self):
        zone = sample_timezone()
        source = Mock(side_effect=[epoch_ns(2026, 3, 8, 6, 59, 59) + 999_000_000,
                                   epoch_ns(2026, 3, 8, 7, 0)])
        clock = ServerClock(source, zone)
        before, after = clock.now(), clock.now()
        self.assertEqual(datetime(2026, 3, 8, 1, 59, 59, 999000), before.schedule_time)
        self.assertEqual(datetime(2026, 3, 8, 3, 0), after.schedule_time)
        self.assertEqual(1, after.server_time_ms - before.server_time_ms)

    def test_fall_back_repeats_wall_time_but_not_epoch(self):
        zone = sample_timezone()
        clock = ServerClock(Mock(side_effect=[epoch_ns(2026, 11, 1, 5, 30),
                                              epoch_ns(2026, 11, 1, 6, 30)]), zone)
        first, second = clock.now(), clock.now()
        self.assertEqual(datetime(2026, 11, 1, 1, 30), first.schedule_time)
        self.assertEqual(first.schedule_time, second.schedule_time)
        self.assertEqual((0, 1), (first.schedule_time.fold, second.schedule_time.fold))
        self.assertEqual(3600000, second.server_time_ms - first.server_time_ms)


if __name__ == "__main__":
    unittest.main()
