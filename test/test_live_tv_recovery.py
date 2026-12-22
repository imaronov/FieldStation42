"""Tests for bounded backend schedule requests and worker lifecycle."""
import unittest
from queue import Full
from unittest.mock import Mock, patch

from fs42.live_schedule_agent import LiveScheduleAgent
from fs42.live_tv.recovery import ScheduleBuildRequests, REQUEST_INTERVAL


class RecoveryTests(unittest.TestCase):
    def test_requests_lazy_deduplicated_and_retry_after_interval(self):
        agent = Mock()
        agent.is_alive.return_value = True
        agent.request_build.return_value = True
        factory = Mock(return_value=agent)
        now = Mock(return_value=10)
        with ScheduleBuildRequests(factory, now) as requests:
            factory.assert_not_called()
            self.assertTrue(requests.request_build("A"))
            self.assertFalse(requests.request_build("A"))
            self.assertTrue(requests.request_build("B"))
            now.return_value += REQUEST_INTERVAL
            self.assertTrue(requests.request_build("A"))
            self.assertEqual(["A", "B", "A"], [c.args[0] for c in agent.request_build.call_args_list])
            factory.assert_called_once_with(request_only=True)
        agent.stop.assert_called_once_with()
        self.assertFalse(requests.request_build("A"))

    def test_failed_submission_throttled_and_dead_worker_replaced(self):
        old, new = Mock(), Mock()
        old.is_alive.return_value = False
        old.request_build.return_value = False
        new.request_build.return_value = True
        factory = Mock(side_effect=[old, new])
        now = Mock(return_value=10)
        with ScheduleBuildRequests(factory, now) as requests:
            self.assertFalse(requests.request_build("A"))
            self.assertFalse(requests.request_build("A"))
            now.return_value += REQUEST_INTERVAL
            self.assertTrue(requests.request_build("A"))
            old.stop.assert_called_once_with()
            self.assertEqual(2, factory.call_count)
        new.stop.assert_called_once_with()

    def test_start_failure_is_retryable(self):
        factory = Mock(side_effect=OSError("private path"))
        now = Mock(return_value=10)
        with ScheduleBuildRequests(factory, now) as requests:
            with self.assertLogs("LiveTV", level="WARNING") as log:
                self.assertFalse(requests.request_build("A"))
            self.assertNotIn("private path", str(log.output))
            self.assertFalse(requests.request_build("A"))
            factory.assert_called_once()

    def test_request_only_queue_full_is_nonblocking(self):
        agent = LiveScheduleAgent.__new__(LiveScheduleAgent)
        agent._request_only = True
        agent._process = Mock()
        agent._process.is_alive.return_value = True
        agent._queue = Mock()
        agent._queue.put_nowait.side_effect = Full
        self.assertFalse(agent.request_build("A"))
        agent._queue.put.assert_not_called()

    def test_request_only_real_process_starts_and_stops(self):
        agent = LiveScheduleAgent(request_only=True)
        try:
            self.assertTrue(agent.is_alive())
        finally:
            agent.stop()
        self.assertEqual(0, agent._process.exitcode)


if __name__ == "__main__":
    unittest.main()
