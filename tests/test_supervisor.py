import os
import signal
import subprocess
import unittest
from unittest.mock import Mock, patch

from scripts.run import _stop_processes, run_application


class SupervisorTests(unittest.TestCase):
    def test_process_exiting_before_forced_kill_does_not_abort_cleanup(self):
        processes = [Mock(pid=12345), Mock(pid=12346)]
        for process in processes:
            process.poll.return_value = None
            process.wait.side_effect = [subprocess.TimeoutExpired("worker", 30), 0]
        with patch("scripts.run.os.name", "posix"), patch("scripts.run.signal.SIGKILL", 9, create=True), patch(
            "scripts.run.os.killpg", side_effect=[None, None, ProcessLookupError(), None], create=True,
        ) as kill_group:
            _stop_processes(processes)
        self.assertEqual(kill_group.call_count, 4)
        self.assertTrue(all(process.wait.call_count == 2 for process in processes))

    def test_repeated_worker_crashes_increase_restart_backoff(self):
        api = Mock()
        api.poll.return_value = None
        first = Mock(returncode=7)
        first.poll.return_value = 7
        second = Mock(returncode=8)
        second.poll.return_value = 8
        healthy = Mock()
        healthy.poll.return_value = None
        stop = Mock()
        stop.is_set.side_effect = [False] * 5 + [True]
        with patch("scripts.run._start_process", side_effect=[api, first, second, healthy]) as start, patch(
            "scripts.run.time.monotonic", side_effect=[0, 0, 2, 4, 4, 6, 9, 9],
        ), patch("scripts.run._stop_processes"), patch("builtins.print") as output:
            self.assertEqual(run_application(8000, stop), 0)
        self.assertEqual(start.call_count, 4)
        messages = [str(call.args[0]) for call in output.call_args_list]
        self.assertTrue(any("Restarting in 1 seconds" in message for message in messages))
        self.assertTrue(any("Restarting in 2 seconds" in message for message in messages))

    def test_worker_restart_keeps_original_api_running(self):
        api = Mock()
        api.poll.return_value = None
        dead_worker = Mock()
        dead_worker.poll.return_value = 7
        dead_worker.returncode = 7
        replacement = Mock()
        replacement.poll.return_value = None
        stop = Mock()
        stop.is_set.side_effect = [False, False, False, True]

        with patch("scripts.run._start_process", side_effect=[api, dead_worker, replacement]) as start, patch(
            "scripts.run.time.monotonic", side_effect=[0, 0, 2, 4, 4],
        ), patch("scripts.run._stop_processes") as shutdown:
            self.assertEqual(run_application(8000, stop), 0)

        self.assertEqual([call.args[0] for call in start.call_args_list], ["API", "Worker", "Worker"])
        shutdown.assert_called_once_with([replacement, api])
        self.assertTrue(stop.wait.called)

    def test_shutdown_requests_cooperation_before_waiting(self):
        process = Mock()
        process.pid = 12345
        process.poll.return_value = None
        process.wait.return_value = 0
        with patch("scripts.run.os.killpg", create=True) as kill_group:
            _stop_processes([process])
        if os.name == "nt":
            process.send_signal.assert_called_once_with(signal.CTRL_BREAK_EVENT)
        else:
            kill_group.assert_called_once_with(process.pid, signal.SIGTERM)
        process.wait.assert_called_once()
        process.terminate.assert_not_called()
        process.kill.assert_not_called()

    def test_forced_tree_cleanup_is_only_used_after_grace_period(self):
        process = Mock()
        process.pid = 12345
        process.poll.return_value = None
        process.wait.side_effect = [subprocess.TimeoutExpired("worker", 30), 0]
        with patch("scripts.run.os.killpg", create=True) as kill_group, patch(
            "scripts.run.subprocess.run",
        ) as force:
            _stop_processes([process])
        if os.name == "nt":
            self.assertEqual(force.call_args.args[0], ["taskkill", "/PID", "12345", "/T", "/F"])
        else:
            kill_group.assert_any_call(process.pid, signal.SIGKILL)
        self.assertEqual(process.wait.call_count, 2)
