import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx

from app import database
from auth_support import app, TEST_AUTH
from app.repositories.jobs import insert_job, reconcile_job
from app.repositories.posts import insert_post
from app.repositories.variants import insert_variants


class ReconciliationSafetyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(setattr, database, "DB_PATH", database.DB_PATH)
        database.DB_PATH = Path(directory.name) / "reconciliation.db"
        database.init_db()
        self.post_id = insert_post("Sample article.")
        self.variant_id = insert_variants(self.post_id, [{
            "platform": "mastodon", "text": "Sample caption.",
        }])[0]["id"]
        self.execute("UPDATE variants SET status = 'approved'")
        self.slot = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()
        with patch("app.repositories.jobs.resolve_publisher", return_value="mastodon"):
            self.job = insert_job(self.variant_id, self.slot)

    async def asyncSetUp(self):
        self.client = httpx.AsyncClient(
            auth=TEST_AUTH,
            transport=httpx.ASGITransport(app=app), base_url="http://testserver",
        )
        self.addAsyncCleanup(self.client.aclose)

    def execute(self, sql, parameters=()):
        with database.connect_db() as connection:
            with connection:
                connection.execute(sql, parameters)

    def row(self, sql, parameters=()):
        with database.connect_db() as connection:
            return connection.execute(sql, parameters).fetchone()

    def attempt(self, *, dispatched=True, outcome="failed"):
        now = datetime.now(timezone.utc).isoformat()
        self.execute(
            """INSERT INTO publish_attempts (
                   job_id, lease_token, started_at, finished_at, outcome,
                   dispatch_started_at, failure_kind, error
               ) VALUES (?, 'test-lease', ?, ?, ?, ?, 'ambiguous', 'Unknown outcome')""",
            (self.job["id"], now, now, outcome, now if dispatched else None),
        )
        self.execute("UPDATE publish_jobs SET status = 'needs_reconciliation'")

    def new_slot(self):
        return (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()

    async def negative_resolution(self):
        return await self.client.post(
            f"/publish-jobs/{self.job['id']}/reconcile",
            json={"resolution": "not_published"},
        )

    async def test_dispatched_mastodon_negative_resolution_is_atomic_and_blocks_reschedule(self):
        self.attempt()
        before = self.row("SELECT status, idempotency_key FROM publish_jobs")
        response = await self.negative_resolution()
        self.assertEqual(response.status_code, 409)
        self.assertIn("dispatched Mastodon", response.text)
        self.assertEqual(self.row("SELECT status, idempotency_key FROM publish_jobs"), before)
        self.assertEqual(self.row("SELECT COUNT(*) FROM job_reconciliations")[0], 0)
        self.assertEqual(self.row("SELECT outcome FROM publish_attempts")[0], "failed")
        with self.assertRaises(RuntimeError):
            insert_job(self.variant_id, self.new_slot())
        self.assertEqual(self.row("SELECT COUNT(*) FROM publish_jobs")[0], 1)

    async def test_earlier_dispatch_cannot_be_hidden_by_configuration_failure(self):
        self.attempt()
        self.attempt(dispatched=False)
        self.execute("UPDATE publish_jobs SET status = 'blocked_configuration'")
        self.assertEqual((await self.negative_resolution()).status_code, 409)
        self.assertEqual(self.row("SELECT COUNT(*) FROM job_reconciliations")[0], 0)

    async def test_saved_real_adapter_is_used_despite_platform_and_configuration_changes(self):
        self.attempt()
        self.execute("UPDATE publish_jobs SET platform = 'mock_x'")
        with patch("app.repositories.jobs.resolve_publisher", return_value="mock_x"):
            self.assertEqual((await self.negative_resolution()).status_code, 409)

    async def test_saved_mock_adapter_keeps_negative_reconciliation_available(self):
        self.execute("UPDATE job_publishers SET adapter = 'mock_x'")
        self.attempt()
        self.assertEqual((await self.negative_resolution()).status_code, 200)
        with patch("app.repositories.jobs.resolve_publisher", return_value="mock_x"):
            replacement = insert_job(self.variant_id, self.new_slot())
        self.assertNotEqual(replacement["idempotency_key"], self.job["idempotency_key"])

    async def test_never_dispatched_configuration_block_can_be_reconciled(self):
        self.attempt(dispatched=False)
        self.execute("UPDATE publish_jobs SET status = 'blocked_configuration'")
        self.assertEqual((await self.negative_resolution()).status_code, 200)
        self.assertEqual((await self.negative_resolution()).status_code, 200)
        with patch("app.repositories.jobs.resolve_publisher", return_value="mastodon"):
            replacement = insert_job(self.variant_id, self.new_slot())
        self.assertNotEqual(replacement["id"], self.job["id"])

    async def test_legacy_negative_reconciliation_cannot_authorize_fresh_key(self):
        self.attempt()
        self.execute("UPDATE publish_jobs SET status = 'reconciled'")
        self.execute(
            """INSERT INTO job_reconciliations (job_id, resolution, resolved_at)
               VALUES (?, 'not_published', ?)""",
            (self.job["id"], datetime.now(timezone.utc).isoformat()),
        )
        self.assertEqual((await self.negative_resolution()).status_code, 409)
        with self.assertRaisesRegex(RuntimeError, "negative reconciliation"):
            insert_job(self.variant_id, self.new_slot())
        self.assertEqual(self.row("SELECT COUNT(*) FROM publish_jobs")[0], 1)

    async def test_legacy_missing_adapter_snapshot_falls_back_to_stored_platform(self):
        self.attempt()
        self.execute("DELETE FROM job_publishers")
        self.assertEqual((await self.negative_resolution()).status_code, 409)

    async def test_known_success_cannot_be_reconciled_as_not_published(self):
        self.execute("UPDATE job_publishers SET adapter = 'mock_x'")
        self.attempt(outcome="success")
        self.assertEqual((await self.negative_resolution()).status_code, 409)
        self.assertEqual(self.row("SELECT outcome FROM publish_attempts")[0], "success")
        self.assertEqual(self.row("SELECT COUNT(*) FROM job_reconciliations")[0], 0)
