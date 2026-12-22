"""
Tests for ScheduleAgentWorker's job ordering, dedup and cooldown rules.

Builds, pruning and station lookups are replaced with recorders, and the
clock is fake, so nothing touches a database.

Running
-------
    env/bin/pytest test/test_live_schedule_agent.py -v
"""

import unittest
import datetime
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
import subprocess
import sys
import tempfile
from pathlib import Path
from queue import Empty

from fs42.live_schedule_agent import (
    CHECK_INTERVAL,
    FIRST_PLAY_FALLBACK,
    REQUEST_COOLDOWN,
    ScheduleAgentWorker,
    LiveScheduleAgent,
    schedule_agent_settings,
)
from fs42.schedule_maintenance_lock import ScheduleMaintenanceLock

CONF = {"amount_to_add": "week", "trigger_add_at": "day"}


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class RecordingWorker(ScheduleAgentWorker):
    def __init__(self, conf=CONF, clock=None, needing_topup=("A", "B", "C")):
        self.clock = clock or FakeClock()
        super().__init__(conf, clock=self.clock)
        self.calls = []
        self.needing_topup = list(needing_topup)
        self.stations = {name: {"network_name": name, "_has_schedule": True} for name in "ABCDE"}
        self.stations["Web"] = {"network_name": "Web", "_has_schedule": False}
        self.fail_builds = False

    def lookup_station(self, network_name):
        return self.stations.get(network_name)

    def build_until_now(self, station):
        self.calls.append(("requested", station["network_name"]))
        if self.fail_builds:
            raise RuntimeError("boom")

    def build_amount(self, station, amount):
        self.calls.append(("topup", station["network_name"], amount))

    def stations_needing_topup(self):
        self.calls.append(("check",))
        return [self.stations[name] for name in self.needing_topup]

    def prune(self):
        self.calls.append(("prune",))

    def request(self, name):
        self.handle_message(("build", name, self.clock()))

    def run_until_idle(self, limit=50):
        for _ in range(limit):
            if not self.has_work():
                return
            self.step()
        raise AssertionError("worker never went idle")

    def builds(self):
        return [c for c in self.calls if c[0] in ("requested", "topup")]


class RequestTests(unittest.TestCase):
    def test_requested_build_prunes_then_builds(self):
        w = RecordingWorker()
        w.request("A")
        w.run_until_idle()
        self.assertEqual([("prune",), ("requested", "A")], w.calls)

    def test_duplicate_requests_while_queued_build_once(self):
        w = RecordingWorker()
        for _ in range(5):
            w.request("A")
        w.run_until_idle()
        self.assertEqual([("requested", "A")], w.builds())

    def test_requests_sent_while_the_build_ran_are_ignored(self):
        w = RecordingWorker()
        sent_during_build = w.clock()
        w.request("A")
        w.clock.advance(30)
        w.run_until_idle()
        w.handle_message(("build", "A", sent_during_build + 10))
        w.run_until_idle()
        self.assertEqual([("requested", "A")], w.builds())
        self.assertNotIn("A", w._warned)

    def test_request_inside_cooldown_is_ignored_and_warned_once(self):
        w = RecordingWorker()
        w.request("A")
        w.run_until_idle()
        w.clock.advance(5)
        with self.assertLogs("ScheduleAgent", level="ERROR") as logs:
            w.request("A")
            w.request("A")
        w.run_until_idle()
        self.assertEqual(1, len(logs.output))
        self.assertEqual([("requested", "A")], w.builds())

    def test_request_after_cooldown_builds_again(self):
        w = RecordingWorker()
        w.request("A")
        w.run_until_idle()
        w.clock.advance(REQUEST_COOLDOWN + 1)
        w.request("A")
        w.run_until_idle()
        requested = [c for c in w.builds() if c[0] == "requested"]
        self.assertEqual([("requested", "A"), ("requested", "A")], requested)

    def test_failed_build_still_starts_cooldown(self):
        w = RecordingWorker()
        w.fail_builds = True
        w.request("A")
        w.run_until_idle()
        w.clock.advance(5)
        with self.assertLogs("ScheduleAgent", level="ERROR"):
            w.request("A")
        w.run_until_idle()
        self.assertEqual([("requested", "A")], w.builds())

    def test_station_without_schedule_is_skipped(self):
        w = RecordingWorker()
        w.request("Web")
        w.request("Nobody")
        w.run_until_idle()
        self.assertEqual([], w.builds())


class TopUpTests(unittest.TestCase):
    def test_no_topups_before_first_play(self):
        w = RecordingWorker()
        self.assertFalse(w.has_work())
        w.run_until_idle()
        self.assertEqual([], w.calls)

    def test_topups_one_station_per_step_after_first_play(self):
        w = RecordingWorker()
        w.handle_message(("first_play",))
        w.run_until_idle()
        self.assertEqual(
            [("prune",), ("check",), ("topup", "A", "week"), ("topup", "B", "week"), ("topup", "C", "week")],
            w.calls,
        )

    def test_topups_start_after_fallback_without_first_play(self):
        w = RecordingWorker()
        w.clock.advance(FIRST_PLAY_FALLBACK)
        w.run_until_idle()
        self.assertIn(("check",), w.calls)

    def test_request_jumps_ahead_of_remaining_topups(self):
        w = RecordingWorker()
        w.handle_message(("first_play",))
        w.step()  # check
        w.step()  # top up A
        w.request("E")
        w.run_until_idle()
        self.assertEqual(
            [("topup", "A", "week"), ("requested", "E"), ("topup", "B", "week"), ("topup", "C", "week")],
            w.builds(),
        )

    def test_check_repeats_hourly(self):
        w = RecordingWorker(needing_topup=())
        w.handle_message(("first_play",))
        w.run_until_idle()
        w.clock.advance(CHECK_INTERVAL - 1)
        self.assertFalse(w.has_work())
        w.clock.advance(1)
        w.run_until_idle()
        self.assertEqual(2, w.calls.count(("check",)))

    def test_unconfigured_agent_prunes_but_never_tops_up(self):
        w = RecordingWorker(conf=None)
        w.handle_message(("first_play",))
        w.run_until_idle()
        self.assertEqual([("prune",)], w.calls)
        w.request("A")
        w.run_until_idle()
        self.assertEqual([("requested", "A")], w.builds())


class FakeQueue:
    def __init__(self, messages):
        self.messages = list(messages)

    def get_nowait(self):
        if not self.messages:
            raise Empty
        return self.messages.pop(0)

    def get(self, timeout=None):
        return self.get_nowait()


class RunLoopTests(unittest.TestCase):
    def test_run_works_through_requests_and_stops(self):
        w = RecordingWorker()

        class StopWhenIdle(FakeQueue):
            def get(self, timeout=None):
                if not self.messages:
                    return ("stop",)
                return self.get_nowait()

        w.run(StopWhenIdle([("build", "A", w.clock()), ("build", "B", w.clock())]))
        self.assertEqual([("requested", "A"), ("requested", "B")], w.builds())


class HeadlessTests(unittest.TestCase):
    def test_live_tv_defaults_are_opt_in_and_explicit_settings_win(self):
        self.assertIsNone(schedule_agent_settings({}))
        self.assertIsNone(schedule_agent_settings({"live_tv": {"enabled": False}}))
        self.assertEqual({"amount_to_add": "day", "trigger_add_at": "day"},
                         schedule_agent_settings({"live_tv": {"enabled": True}}))
        self.assertEqual(CONF, schedule_agent_settings({"schedule_agent": CONF,
                                                       "live_tv": {"enabled": True}}))

    def test_headless_first_play_activates_maintenance_immediately(self):
        w = RecordingWorker()
        w.handle_message(("first_play",))  # standalone console startup
        w.run_until_idle()
        self.assertEqual([("topup", name, "week") for name in "ABC"], w.builds())
        w.clock.advance(CHECK_INTERVAL)
        w.run_until_idle()
        self.assertEqual(2, w.calls.count(("check",)))

    def test_nonowner_handles_requests_without_duplicate_periodic_maintenance(self):
        w = RecordingWorker()
        w._maintenance_owner = False
        w.handle_message(("first_play",))
        w.request("A")
        w.run_until_idle()
        self.assertEqual([("requested", "A")], w.calls)
        w._maintenance_owner = True
        w.run_until_idle()
        self.assertIn(("check",), w.calls)

    def test_request_only_never_prunes_tops_up_or_acquires_lease(self):
        w = RecordingWorker()
        w._request_only = True
        w._maintenance_owner = False
        w._maintenance_lock = MagicMock()
        w.refresh_stations = MagicMock()
        w.clock.advance(FIRST_PLAY_FALLBACK + CHECK_INTERVAL)
        w.handle_message(("first_play",))
        w.request("A")
        w.run(FakeQueue([("build", "B", w.clock())]), parent_alive=lambda: len(w.calls) < 2)
        self.assertEqual([("requested", "A"), ("requested", "B")], w.calls)
        w._maintenance_lock.acquire.assert_not_called()
        self.assertEqual(2, w.refresh_stations.call_count)

    def test_worker_takes_over_in_run_loop(self):
        w = RecordingWorker(needing_topup=("A",))
        w._maintenance_owner = False
        w.refresh_stations = lambda: None

        class Lease:
            attempts = 0

            def acquire(self):
                self.attempts += 1
                return self.attempts > 1

        w._maintenance_lock = Lease()

        class TakeoverQueue(FakeQueue):
            def get(self, timeout=None):
                if w._maintenance_owner:
                    return ("stop",)
                raise Empty

        w.run(TakeoverQueue([("first_play",), ("build", "B", w.clock())]))
        self.assertEqual([("requested", "B"), ("topup", "A", "week")], w.builds())

    def test_maintenance_lock_excludes_and_recovers_after_process_exit(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "schedule.db"
            lock = ScheduleMaintenanceLock(db)
            script = ("import sys; from fs42.schedule_maintenance_lock import ScheduleMaintenanceLock; "
                      "lock=ScheduleMaintenanceLock(sys.argv[1]); print(lock.acquire(), flush=True); "
                      "sys.stdin.read()")
            with subprocess.Popen([sys.executable, "-u", "-c", script, str(db)],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as child:
                try:
                    self.assertEqual("True", child.stdout.readline().strip())
                    self.assertFalse(lock.acquire())
                    other = ScheduleMaintenanceLock(Path(tmp) / "different.db")
                    try:
                        self.assertTrue(other.acquire())
                    finally:
                        other.close()
                finally:
                    child.kill()
                    child.wait(timeout=5)
            try:
                self.assertTrue(lock.acquire())
            finally:
                lock.close()

    def test_stale_schedule_catches_up_before_topup(self):
        w = ScheduleAgentWorker(CONF, ensure_current=True)
        stale = datetime.datetime.now() - datetime.timedelta(days=2)
        current = datetime.datetime.now() + datetime.timedelta(hours=2)
        extents = MagicMock(side_effect=[(None, stale), (None, current)])
        builder = MagicMock()
        w.build_until_now = MagicMock()
        with patch.dict(sys.modules, {
            "fs42.build_lock": SimpleNamespace(station_build_lock=lambda *a, **kw: nullcontext()),
            "fs42.liquid_api": SimpleNamespace(LiquidAPI=SimpleNamespace(get_extents=extents)),
            "fs42.liquid_schedule": SimpleNamespace(LiquidSchedule=builder),
        }):
            station = {"network_name": "A"}
            w.build_amount(station, "week")
            w.build_until_now.assert_called_once_with(station)
            builder.return_value.add_amount.assert_called_once_with("week")

    def test_spawned_agent_stops_without_display_or_player(self):
        agent = LiveScheduleAgent()
        self.assertTrue(agent._process.is_alive())
        agent.stop()
        self.assertEqual(0, agent._process.exitcode)


if __name__ == "__main__":
    unittest.main()
