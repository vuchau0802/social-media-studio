import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import httpx

from app import database
from auth_support import app, TEST_AUTH, verified_publication_for_repository_test
from app.repositories.jobs import insert_job, reconcile_job
from app.repositories.posts import insert_post
from app.repositories.variants import insert_variants
from app.publishers.errors import ConfigurationError, UnpublishedConfigurationError
from app.publishers.mastodon import MastodonPublisher
from app.repositories.worker import claim_due_job, finish_attempt
from app.worker import run_once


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

    def make_due(self):
        past = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
        self.execute("UPDATE publish_jobs SET scheduled_at = ?", (past,))
        self.execute("UPDATE job_retry_state SET next_attempt_at = ?", (past,))
        self.execute("UPDATE job_leases SET expires_at = ?", (past,))

    async def test_confirmed_auth_rejections_allow_negative_reconciliation_and_rescheduling(self):
        for status in (401, 403):
            with self.subTest(status=status):
                self.execute("DELETE FROM job_reconciliations")
                self.execute("UPDATE publish_jobs SET status = 'pending'")
                self.make_due()
                publisher = MastodonPublisher(
                    "https://example.social", "dummy-token",
                    transport=httpx.MockTransport(lambda request: httpx.Response(status)),
                )
                with patch("app.worker.get_publisher", return_value=publisher):
                    self.assertTrue(run_once())
                row = self.row(
                    """SELECT dispatch_started_at, publication_excluded, outcome
                       FROM publish_attempts ORDER BY id DESC LIMIT 1"""
                )
                self.assertIsNotNone(row[0])
                self.assertEqual(row[1:], (1, "failed"))
                self.assertEqual(self.row("SELECT status FROM publish_jobs")[0], "blocked_configuration")
                self.assertEqual((await self.negative_resolution()).status_code, 200)
        with patch("app.repositories.jobs.resolve_publisher", return_value="mastodon"):
            replacement = insert_job(self.variant_id, self.new_slot())
        self.assertNotEqual(replacement["idempotency_key"], self.job["idempotency_key"])

    async def test_explicit_pre_send_configuration_failure_allows_negative_resolution(self):
        self.make_due()
        publisher = Mock()
        publisher.publish.side_effect = UnpublishedConfigurationError("Local credentials unavailable before send.")
        with patch("app.worker.get_publisher", return_value=publisher):
            self.assertTrue(run_once())
        self.assertEqual(self.row("SELECT publication_excluded FROM publish_attempts")[0], 1)
        self.assertEqual((await self.negative_resolution()).status_code, 200)

    async def test_generic_post_dispatch_configuration_error_remains_ambiguous(self):
        self.make_due()
        publisher = Mock()
        publisher.publish.side_effect = ConfigurationError("Unclassified failure after entering adapter.")
        with patch("app.worker.get_publisher", return_value=publisher):
            self.assertTrue(run_once())
        self.assertEqual(self.row("SELECT status FROM publish_jobs")[0], "needs_reconciliation")
        self.assertEqual(self.row("SELECT publication_excluded FROM publish_attempts")[0], 0)
        self.assertEqual(self.row("SELECT COUNT(*) FROM job_retry_state")[0], 0)
        self.assertEqual((await self.negative_resolution()).status_code, 409)
        self.assertIsNone(claim_due_job())

    async def test_configuration_label_alone_cannot_prove_no_publication(self):
        self.attempt()
        self.execute("UPDATE publish_attempts SET failure_kind = 'configuration'")
        self.execute("UPDATE publish_jobs SET status = 'blocked_configuration'")
        self.assertEqual((await self.negative_resolution()).status_code, 409)

    async def test_earlier_ambiguous_dispatch_survives_later_verified_rejection(self):
        self.attempt()
        earlier_attempt_id = self.row("SELECT MAX(id) FROM publish_attempts")[0]
        self.attempt()
        self.execute(
            """UPDATE publish_attempts SET publication_excluded = 1, failure_kind = 'configuration'
               WHERE id = (SELECT MAX(id) FROM publish_attempts)"""
        )
        self.execute("UPDATE publish_jobs SET status = 'blocked_configuration'")
        self.make_due()
        self.assertIsNone(claim_due_job())
        self.assertEqual(self.row("SELECT COUNT(*) FROM publish_attempts")[0], 2)
        self.assertEqual(self.row("SELECT status FROM publish_jobs")[0], "needs_reconciliation")
        self.assertEqual((await self.negative_resolution()).status_code, 409)
        reconcile_job(
            self.job["id"], "published", "123", "https://example.social/@test/123",
            verification=verified_publication_for_repository_test(
                self.job["id"], "123", "https://example.social/@test/123",
                attempt_id=earlier_attempt_id,
            ),
        )
        self.assertEqual(self.row("SELECT outcome FROM publish_attempts ORDER BY id LIMIT 1")[0], "success")
        self.assertEqual(self.row("SELECT outcome FROM publish_attempts ORDER BY id DESC LIMIT 1")[0], "failed")

    async def test_corrected_credentials_recover_original_job_with_original_key(self):
        self.make_due()
        keys = []

        def reject(request):
            keys.append(request.headers["Idempotency-Key"])
            return httpx.Response(401)

        def accept(request):
            keys.append(request.headers["Idempotency-Key"])
            return httpx.Response(200, json={"id": "123", "url": "https://example.social/@test/123"})

        for handler in (reject, accept):
            publisher = MastodonPublisher(
                "https://example.social", "dummy-token",
                transport=httpx.MockTransport(handler),
            )
            self.make_due()
            with patch("app.worker.get_publisher", return_value=publisher):
                self.assertTrue(run_once())
        self.assertEqual(keys, [self.job["idempotency_key"]] * 2)
        self.assertEqual(self.row("SELECT COUNT(*) FROM publish_jobs")[0], 1)
        self.assertEqual(self.row("SELECT status FROM publish_jobs")[0], "published")
        self.assertEqual(self.row("SELECT COUNT(*) FROM publish_attempts WHERE outcome = 'success'")[0], 1)

    async def test_stale_worker_cannot_write_no_publication_evidence(self):
        self.make_due()
        stale = claim_due_job()
        self.make_due()
        replacement = claim_due_job()
        self.assertNotEqual(stale["lease_token"], replacement["lease_token"])
        self.assertFalse(finish_attempt(
            stale, "failed", publication_excluded=True,
            failure_kind="configuration", failure_state="blocked_configuration",
        ))
        self.assertEqual(self.row(
            "SELECT publication_excluded FROM publish_attempts WHERE id = ?",
            (stale["attempt_id"],),
        )[0], 0)

    async def test_legacy_attempts_are_migrated_without_inferred_safety(self):
        self.attempt()
        self.execute("UPDATE publish_attempts SET failure_kind = 'configuration'")
        self.execute("ALTER TABLE publish_attempts DROP COLUMN publication_excluded")
        self.execute("DROP TABLE schema_migrations")
        database.init_db()
        self.assertEqual(self.row("SELECT publication_excluded FROM publish_attempts")[0], 0)
        self.assertEqual((await self.negative_resolution()).status_code, 409)

    async def test_rate_limit_rejection_records_no_publication_evidence(self):
        self.make_due()
        publisher = MastodonPublisher(
            "https://example.social", "dummy-token",
            transport=httpx.MockTransport(lambda request: httpx.Response(429, headers={"Retry-After": "45"})),
        )
        with patch("app.worker.get_publisher", return_value=publisher):
            self.assertTrue(run_once())
        database.init_db()
        self.assertEqual(self.row("SELECT publication_excluded FROM publish_attempts")[0], 1)
        self.assertEqual(self.row("SELECT status FROM publish_jobs")[0], "pending")
        self.execute("UPDATE publish_jobs SET status = 'failed'")
        self.assertEqual((await self.negative_resolution()).status_code, 200)

    async def test_success_cannot_be_recorded_as_excluded_publication(self):
        self.make_due()
        job = claim_due_job()
        with self.assertRaises(ValueError):
            finish_attempt(job, "success", publication_excluded=True)
        self.assertEqual(self.row("SELECT outcome, publication_excluded FROM publish_attempts"), ("started", 0))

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
