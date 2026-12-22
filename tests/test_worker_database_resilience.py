import sqlite3
import unittest
from threading import Event
from unittest.mock import patch

from app.database import is_transient_sqlite_error
from app.worker import serve_worker


def busy_error():
    error = sqlite3.OperationalError("database is locked")
    error.sqlite_errorcode = sqlite3.SQLITE_BUSY
    return error


class WorkerDatabaseResilienceTests(unittest.TestCase):
    def setUp(self):
        self.stop = Event()
        for name in ("init_db", "record_heartbeat", "remove_heartbeat"):
            replacement = patch(f"app.worker.{name}")
            setattr(self, name, replacement.start())
            self.addCleanup(replacement.stop)

        replacement = patch.object(self.stop, "wait", return_value=False)
        self.wait = replacement.start()
        self.addCleanup(replacement.stop)

        def complete_iteration(stop):
            stop.set()
            return True

        replacement = patch("app.worker.run_once", side_effect=complete_iteration)
        self.run = replacement.start()
        self.addCleanup(replacement.stop)

    def test_busy_locked_and_extended_codes_are_transient(self):
        for code in (
            sqlite3.SQLITE_BUSY,
            sqlite3.SQLITE_LOCKED,
            sqlite3.SQLITE_BUSY | (2 << 8),
        ):
            error = sqlite3.OperationalError("private details")
            error.sqlite_errorcode = code
            self.assertTrue(is_transient_sqlite_error(error))
        self.assertTrue(is_transient_sqlite_error(
            sqlite3.OperationalError("database table is locked")
        ))

    def test_other_database_errors_are_not_transient(self):
        for error in (
            sqlite3.OperationalError("no such table: missing"),
            sqlite3.OperationalError("disk I/O error"),
            sqlite3.IntegrityError("constraint failed"),
            ValueError("database is locked"),
        ):
            self.assertFalse(is_transient_sqlite_error(error))

    def test_startup_contention_is_retried(self):
        self.init_db.side_effect = [busy_error(), None]
        serve_worker(self.stop)
        self.assertEqual(self.init_db.call_count, 2)
        self.run.assert_called_once_with(self.stop)
        self.wait.assert_called_once_with(1)
        self.remove_heartbeat.assert_called_once()

    def test_heartbeat_contention_is_retried(self):
        self.record_heartbeat.side_effect = [busy_error(), None]
        serve_worker(self.stop)
        self.init_db.assert_called_once()
        self.assertEqual(self.record_heartbeat.call_count, 2)
        self.run.assert_called_once_with(self.stop)
        self.wait.assert_called_once_with(1)

    def test_backoff_is_capped_and_resets_after_healthy_cycle(self):
        calls = 0

        def iteration(stop):
            nonlocal calls
            calls += 1
            if calls <= 7 or calls == 9:
                raise busy_error()
            if calls == 10:
                stop.set()
            return True

        self.run.side_effect = iteration
        serve_worker(self.stop)
        self.assertEqual(
            [call.args[0] for call in self.wait.call_args_list],
            [1, 2, 4, 8, 16, 30, 30, 1],
        )
        self.assertEqual(self.run.call_count, 10)

    def test_shutdown_interrupts_backoff(self):
        self.init_db.side_effect = busy_error()
        self.wait.side_effect = lambda timeout: self.stop.set()
        serve_worker(self.stop)
        self.init_db.assert_called_once()
        self.run.assert_not_called()
        self.record_heartbeat.assert_not_called()
        self.remove_heartbeat.assert_not_called()

    def test_nontransient_failure_stops_without_retry_or_private_details(self):
        self.init_db.side_effect = sqlite3.DatabaseError("private-corruption-details")
        with self.assertLogs("app.worker", level="ERROR") as logs:
            with self.assertRaises(SystemExit) as caught:
                serve_worker(self.stop)
        self.wait.assert_not_called()
        self.assertNotIn(
            "private-corruption-details",
            str(caught.exception) + " ".join(logs.output),
        )
