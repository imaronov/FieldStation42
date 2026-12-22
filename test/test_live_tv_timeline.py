"""Pure timeline projection tests (no media or database dependencies)."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import unittest

from fs42.block_plan import BlockPlanEntry
from fs42.live_tv.clock import ServerClock
from fs42.live_tv.timeline import TimelineError, resolve_timing
from test.test_live_tv_clock import epoch_ns, sample_timezone


def timing_for(clock, instant, start, end, *, duration=None, skip=15):
    reading = clock.at_epoch_ms(instant)
    entry = BlockPlanEntry("/private/media.mp4", skip,
                           duration if duration is not None else (end - start).total_seconds())
    plan = [entry]
    block = SimpleNamespace(start_time=start, end_time=end, plan=plan)
    point = SimpleNamespace(index=0, offset=(reading.schedule_time - start).total_seconds(), plan=plan)
    lookup = SimpleNamespace(block=block, point=point, entry=entry)
    return resolve_timing(lookup, reading, clock)


class TimelineTests(unittest.TestCase):
    def test_fractional_boundaries_round_up_and_offsets_round_down(self):
        clock = ServerClock(schedule_timezone=timezone.utc)
        start = datetime(2026, 12, 22, 10, 0, 0, 123500)
        epoch = epoch_ns(2026, 12, 22, 10, 0) // 1_000_000
        timing = timing_for(clock, epoch + 124, start, start + timedelta(seconds=1.2345),
                            skip=2.3456)
        self.assertEqual((epoch + 124, epoch + 1358), (timing.entry_start_ms, timing.entry_end_ms))
        self.assertEqual((2345, 0, 2345), (timing.source_offset_ms, timing.live_offset_ms, timing.source_seek_ms))
        self.assertEqual(3579, timing.source_end_ms)
        self.assertEqual(1234, timing.remaining_media_ms)

    def test_spring_forward_splits_entry_but_not_contiguous_program(self):
        clock = ServerClock(schedule_timezone=sample_timezone())
        transition = epoch_ns(2026, 3, 8, 7, 0) // 1_000_000
        start, end = datetime(2026, 3, 8, 1, 30), datetime(2026, 3, 8, 3, 30)
        before = timing_for(clock, transition - 1, start, end)
        after = timing_for(clock, transition, start, end)
        self.assertEqual((transition - 1800000, transition + 1800000),
                         (before.program_start_ms, before.program_end_ms))
        self.assertEqual((before.program_start_ms, before.program_end_ms),
                         (after.program_start_ms, after.program_end_ms))
        self.assertEqual(transition, before.valid_until_ms)
        self.assertEqual(transition, after.entry_start_ms)
        self.assertEqual((1799999, 5400000), (before.live_offset_ms, after.live_offset_ms))
        self.assertEqual(transition + 1800000, after.entry_end_ms)
        self.assertEqual(1, before.remaining_media_ms)
        self.assertEqual(1800000, after.remaining_media_ms)
        self.assertEqual(1815000, before.source_end_ms)
        self.assertEqual(7215000, after.source_end_ms)

    def test_spring_boundary_in_skipped_hour_projects_to_transition(self):
        clock = ServerClock(schedule_timezone=sample_timezone())
        transition = epoch_ns(2026, 3, 8, 7, 0) // 1_000_000
        result = timing_for(clock, transition, datetime(2026, 3, 8, 2, 15),
                            datetime(2026, 3, 8, 3, 15))
        self.assertEqual(transition, result.program_start_ms)
        self.assertEqual(transition + 900000, result.program_end_ms)
        self.assertEqual(2700000, result.live_offset_ms)

    def test_fall_repeated_hour_restarts_wall_clock_seek_at_transition(self):
        clock = ServerClock(schedule_timezone=sample_timezone())
        transition = epoch_ns(2026, 11, 1, 6, 0) // 1_000_000
        start, end = datetime(2026, 11, 1, 0, 30), datetime(2026, 11, 1, 2, 30)
        first = timing_for(clock, transition - 1800000, start, end)
        second = timing_for(clock, transition + 1800000, start, end)
        self.assertEqual(first.live_offset_ms, second.live_offset_ms)
        self.assertEqual((transition - 5400000, transition + 5400000),
                         (first.program_start_ms, first.program_end_ms))
        self.assertEqual((first.program_start_ms, first.program_end_ms),
                         (second.program_start_ms, second.program_end_ms))
        self.assertEqual(transition, first.valid_until_ms)
        self.assertEqual(transition, second.entry_start_ms)
        self.assertEqual(transition + 5400000, second.entry_end_ms)
        self.assertEqual(1800000, first.remaining_media_ms)
        self.assertEqual(3600000, second.remaining_media_ms)

    def test_repeated_program_with_gap_has_distinct_occurrences(self):
        clock = ServerClock(schedule_timezone=sample_timezone())
        transition = epoch_ns(2026, 11, 1, 6, 0) // 1_000_000
        start, end = datetime(2026, 11, 1, 1, 10), datetime(2026, 11, 1, 1, 50)
        a = timing_for(clock, transition - 1800000, start, end)
        b = timing_for(clock, transition + 1800000, start, end)
        self.assertEqual(3600000, b.program_start_ms - a.program_start_ms)
        self.assertEqual(3600000, b.program_end_ms - a.program_end_ms)
        self.assertLess(a.program_end_ms, b.program_start_ms)

    def test_invalid_selected_duration_and_skip_rejected(self):
        clock = ServerClock(schedule_timezone=timezone.utc)
        start = datetime(2026, 12, 22, 10)
        epoch = epoch_ns(2026, 12, 22, 10, 0) // 1_000_000
        for duration, skip in [(0, 0), (-1, 0), (float("nan"), 0), (60, -1), (60, float("inf"))]:
            with self.subTest(duration=duration, skip=skip), self.assertRaises(TimelineError):
                timing_for(clock, epoch, start, start + timedelta(seconds=60), duration=duration, skip=skip)


if __name__ == "__main__":
    unittest.main()
