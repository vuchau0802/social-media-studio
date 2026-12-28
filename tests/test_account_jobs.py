import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app import database
from app.publishers.base import PublishResult
from app.publishers.errors import ConfigurationError
from app.repositories.accounts import save_account
from app.repositories.history import list_publish_history
from app.repositories.jobs import insert_job, list_jobs
from app.security.token_cipher import TokenCipher
from app.worker import run_once
from app.repositories.worker import claim_due_job, mark_dispatch_started


class AccountJobTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)

        original = database.DB_PATH
        self.addCleanup(setattr, database, "DB_PATH", original)
        database.DB_PATH = Path(directory.name) / "account-jobs.db"
        database.init_db()

        environment = patch.dict(os.environ, {
            "PUBLISHER_MASTODON": "mastodon",
            "PUBLISHER_MOCK_X": "mock_x",
        })
        environment.start()
        self.addCleanup(environment.stop)

        self.cipher = TokenCipher(AESGCM.generate_key(bit_length=256))
        self.account = self.save_account("123")
        self.slot = (
            datetime.now(timezone.utc) - timedelta(minutes=1)
        ).isoformat(timespec="microseconds")

        with database.connect_db() as connection:
            with connection:
                connection.execute(
                    "INSERT INTO posts (id, markdown) VALUES (1, 'Article')"
                )
                connection.executemany(
                    """
                    INSERT INTO variants (
                        id, post_id, platform, text, status
                    ) VALUES (?, 1, ?, 'Approved text.', 'approved')
                    """,
                    [(1, "mastodon"), (2, "mock_x")],
                )

    def save_account(self, provider_id):
        return save_account(
            "https://account.example",
            provider_id,
            "demo-user",
            "dummy-token",
            cipher=self.cipher,
        )

    def test_different_slot_is_rejected_while_same_slot_is_idempotent(self):
        first = insert_job(1, self.slot, account_id=self.account["id"])
        repeated = insert_job(1, self.slot, account_id=self.account["id"])
        self.assertEqual(first["idempotency_key"], repeated["idempotency_key"])
        for status in ("pending", "processing", "published"):
            with self.subTest(status=status):
                with database.connect_db() as connection:
                    with connection:
                        connection.execute("UPDATE publish_jobs SET status = ?", (status,))
                with self.assertRaisesRegex(RuntimeError, "already has"):
                    insert_job(1, self.slot + "0", account_id=self.account["id"])
        self.assertEqual(len(list_jobs()), 1)

    def add_legacy_duplicate(self):
        with database.connect_db() as connection:
            with connection:
                cursor = connection.execute(
                    """INSERT INTO publish_jobs (variant_id, scheduled_at, platform, text, idempotency_key)
                       VALUES (1, ?, 'mastodon', 'Approved text.', 'legacy-duplicate')""",
                    ((datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(),),
                )
                return cursor.lastrowid

    def test_concurrent_different_slots_create_only_one_job(self):
        def schedule(index):
            slot = (datetime.now(timezone.utc) + timedelta(minutes=index + 1)).isoformat()
            try:
                return insert_job(1, slot, account_id=self.account["id"])
            except RuntimeError:
                return None
        with ThreadPoolExecutor(max_workers=4) as executor:
            jobs = list(executor.map(schedule, range(8)))
        self.assertEqual(sum(job is not None for job in jobs), 1)
        self.assertEqual(len(list_jobs()), 1)

    def test_published_variant_cannot_dispatch_a_legacy_duplicate(self):
        insert_job(1, self.slot, account_id=self.account["id"])
        publisher = Mock()
        publisher.publish.return_value = PublishResult("123", "https://account.example/@demo/123")
        with patch("app.worker.get_publisher", return_value=publisher):
            self.assertTrue(run_once())
        self.add_legacy_duplicate()
        with patch("app.worker.get_publisher") as factory:
            self.assertFalse(run_once())
            factory.assert_not_called()
        self.assertEqual(publisher.publish.call_count, 1)

    def test_legacy_duplicate_cannot_be_claimed_while_first_job_is_owned(self):
        insert_job(1, self.slot, account_id=self.account["id"])
        duplicate = self.add_legacy_duplicate()
        first = claim_due_job()
        self.assertIsNone(claim_due_job())
        self.assertTrue(mark_dispatch_started(first))
        with database.connect_db() as connection:
            self.assertEqual(connection.execute("SELECT status FROM publish_jobs WHERE id = ?", (duplicate,)).fetchone()[0], "needs_reconciliation")

    def test_dispatch_guard_blocks_previously_claimed_duplicate(self):
        insert_job(1, self.slot, account_id=self.account["id"])
        duplicate = self.add_legacy_duplicate()
        with patch("app.repositories.worker.has_conflicting_variant_job", return_value=False):
            first = claim_due_job()
            second = claim_due_job()
        self.assertEqual(second["id"], duplicate)
        self.assertTrue(mark_dispatch_started(first))
        self.assertFalse(mark_dispatch_started(second))
        with database.connect_db() as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM publish_attempts WHERE dispatch_started_at IS NOT NULL").fetchone()[0], 1)

    def test_job_saves_account_and_exposes_its_id(self):
        job = insert_job(
            1, self.slot, account_id=self.account["id"],
        )

        self.assertEqual(job["account_id"], self.account["id"])
        self.assertEqual(job["adapter"], "mastodon")
        self.assertEqual(
            list_jobs()[0]["account_id"],
            self.account["id"],
        )

    def test_repeated_schedule_preserves_account_adapter_and_key(self):
        first = insert_job(
            1, self.slot, account_id=self.account["id"],
        )

        with patch.dict(os.environ, {"PUBLISHER_MASTODON": "mock_x"}):
            second = insert_job(
                1, self.slot, account_id=self.account["id"],
            )

        self.assertEqual(first, second)

    def test_existing_slot_cannot_switch_accounts(self):
        first = insert_job(
            1, self.slot, account_id=self.account["id"],
        )
        other = self.save_account("456")

        for account_id in (None, other["id"]):
            with self.assertRaises(RuntimeError):
                insert_job(1, self.slot, account_id=account_id)

        self.assertEqual(len(list_jobs()), 1)
        self.assertEqual(list_jobs()[0]["account_id"], first["account_id"])

    def test_missing_account_rolls_back_job_creation(self):
        with self.assertRaises(LookupError):
            insert_job(1, self.slot, account_id=999)

        self.assertEqual(list_jobs(), [])

    def test_mock_adapters_cannot_receive_connected_accounts(self):
        with patch.dict(os.environ, {"PUBLISHER_MASTODON": "mock_x"}):
            for variant_id in (1, 2):
                with self.assertRaises(ValueError):
                    insert_job(
                        variant_id,
                        self.slot,
                        account_id=self.account["id"],
                    )

        self.assertEqual(list_jobs(), [])

    def test_worker_uses_saved_account_and_history_reports_it(self):
        insert_job(1, self.slot, account_id=self.account["id"])
        publisher = Mock()
        publisher.publish.return_value = PublishResult(
            post_id="post-123",
            url="https://account.example/@demo-user/post-123",
        )

        with patch(
            "app.worker.get_publisher",
            return_value=publisher,
        ) as factory:
            self.assertTrue(run_once())

        factory.assert_called_once_with(
            "mastodon",
            account_id=self.account["id"],
        )
        self.assertEqual(list_jobs()[0]["status"], "published")
        self.assertEqual(
            list_publish_history()[0]["account_id"],
            self.account["id"],
        )

    def test_unavailable_account_credentials_block_without_static_fallback(self):
        insert_job(1, self.slot, account_id=self.account["id"])

        with patch(
            "app.publishers.registry.load_token_cipher",
            side_effect=ConfigurationError("Encryption unavailable."),
        ):
            with patch(
                "app.publishers.registry.load_mastodon_settings",
            ) as static_settings:
                self.assertTrue(run_once())

        static_settings.assert_not_called()
        self.assertEqual(list_jobs()[0]["status"], "blocked_configuration")

    def set_account_status(self, status):
        with database.connect_db() as connection:
            with connection:
                connection.execute(
                    """
                    UPDATE connected_accounts
                    SET connection_status = ?
                    WHERE id = ?
                    """,
                    (status, self.account["id"]),
                )

    def test_inactive_account_cannot_receive_new_jobs(self):
        for status in ("revocation_pending", "revoked"):
            with self.subTest(status=status):
                self.set_account_status(status)

                with self.assertRaises(RuntimeError):
                    insert_job(
                        1,
                        self.slot,
                        account_id=self.account["id"],
                    )

                self.assertEqual(list_jobs(), [])

    def test_queued_job_blocks_after_account_becomes_inactive(self):
        insert_job(1, self.slot, account_id=self.account["id"])
        self.set_account_status("revocation_pending")

        with patch(
            "app.publishers.registry.load_token_cipher",
            return_value=self.cipher,
        ):
            with patch(
                "app.publishers.registry.load_mastodon_settings",
            ) as static_settings:
                self.assertTrue(run_once())

        static_settings.assert_not_called()
        self.assertEqual(list_jobs()[0]["status"], "blocked_configuration")

        with database.connect_db() as connection:
            marker = connection.execute(
                "SELECT dispatch_started_at FROM publish_attempts"
            ).fetchone()[0]
        self.assertIsNone(marker)

    def test_revocation_after_credentials_load_prevents_dispatch(self):
        insert_job(1, self.slot, account_id=self.account["id"])
        publisher = Mock()

        def load_then_disable(*args, **kwargs):
            self.set_account_status("revocation_pending")
            return publisher

        with patch(
            "app.worker.get_publisher",
            side_effect=load_then_disable,
        ):
            self.assertTrue(run_once())

        publisher.publish.assert_not_called()
        self.assertEqual(list_jobs()[0]["status"], "blocked_configuration")

        with database.connect_db() as connection:
            marker = connection.execute(
                "SELECT dispatch_started_at FROM publish_attempts"
            ).fetchone()[0]
        self.assertIsNone(marker)
