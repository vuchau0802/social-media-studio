import os
import signal
import subprocess
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from textwrap import dedent
from unittest.mock import Mock, patch
import sqlite3
import httpx
import json
from uuid import UUID

from app import database
from app.config import load_mastodon_settings
from auth_support import app, TEST_AUTH, verified_publication_for_repository_test
from app.publishers.base import PublishResult
from app.publishers.errors import (
    AmbiguousPublishError, ConfigurationError, PublishError,
    RetryablePublishError, public_error_details,
)
from app.publishers.mastodon import MastodonPublisher
from app.publishers.mock import MockXPublisher
from app.repositories.jobs import insert_job, reconcile_job, resume_blocked_job
from app.repositories.worker import claim_due_job, finish_attempt, mark_dispatch_started
from app.worker import main as worker_main, run_once, serve_worker
from app.repositories.heartbeats import (
    has_active_worker,
    record_heartbeat,
    remove_heartbeat,
)
from app.repositories.accounts import save_account
from app.security.token_cipher import TokenCipher

class DatabaseFixture:
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        original_path = database.DB_PATH
        self.addCleanup(setattr, database, "DB_PATH", original_path)
        database.DB_PATH = Path(directory.name) / "review.db"
        database.init_db()

        due = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
        with database.connect_db() as connection:
            with connection:
                connection.execute("INSERT INTO posts (id, markdown) VALUES (1, 'Sample article.')")
                connection.execute(
                    """
                    INSERT INTO variants (id, post_id, platform, text, status)
                    VALUES (1, 1, 'mock_x', 'Sample draft.', 'approved')
                    """
                )
                connection.execute(
                    """
                    INSERT INTO publish_jobs (
                        variant_id, scheduled_at, platform, text, idempotency_key
                    ) VALUES (1, ?, 'mock_x', 'Sample draft.', 'review-key')
                    """,
                    (due,),
                )

    def row(self, sql, parameters=()):
        with database.connect_db() as connection:
            return connection.execute(sql, parameters).fetchone()

    def execute(self, sql, parameters=()):
        with database.connect_db() as connection:
            with connection:
                connection.execute(sql, parameters)

    def use_mastodon(self):
        self.execute("UPDATE variants SET platform = 'mastodon'")
        self.execute("UPDATE publish_jobs SET platform = 'mastodon'")

    def make_due(self):
        past = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
        self.execute("UPDATE job_leases SET expires_at = ?", (past,))
        self.execute("UPDATE job_retry_state SET next_attempt_at = ?", (past,))


class ReviewRegressionTests(DatabaseFixture, unittest.TestCase):
    def test_database_contention_after_acceptance_does_not_resend(self):
        self.use_mastodon()
        stop = Event()
        waits = []

        def accept(text, key):
            publication = MockXPublisher().publish(text, key)
            return PublishResult(
                publication.post_id,
                f"https://example.org/@test/{publication.post_id}",
            )

        publisher = Mock()
        publisher.publish.side_effect = accept
        error = sqlite3.OperationalError("database is locked")
        error.sqlite_errorcode = sqlite3.SQLITE_BUSY

        def wait(seconds):
            waits.append(seconds)
            if len(waits) == 1:
                self.make_due()
            else:
                stop.set()
            return stop.is_set()

        with patch(
            "app.worker.get_publisher", return_value=publisher,
        ), patch(
            "app.worker.finish_attempt", side_effect=error,
        ) as finish, patch.object(stop, "wait", side_effect=wait):
            serve_worker(stop)

        publisher.publish.assert_called_once()
        finish.assert_called_once()
        self.assertEqual(self.row("SELECT COUNT(*) FROM mock_publications")[0], 1)
        self.assertEqual(self.row("SELECT status FROM publish_jobs")[0], "needs_reconciliation")
        self.assertEqual(self.row("SELECT COUNT(*) FROM publish_attempts")[0], 1)
        self.assertEqual(waits, [1, 2])

    def test_mastodon_dispatch_marker_survives_process_exit(self):
        self.use_mastodon()
        code = dedent("""
            import os
            import sys
            from pathlib import Path
            import httpx
            from app import database
            from app.publishers.mastodon import MastodonPublisher
            from app.publishers.mock import MockXPublisher
            from app.repositories.worker import claim_due_job, mark_dispatch_started

            database.DB_PATH = Path(sys.argv[1])
            job = claim_due_job()
            assert mark_dispatch_started(job)

            def accept(request):
                receipt = MockXPublisher().publish(job['text'], job['idempotency_key'])
                return httpx.Response(200, json={
                    'id': receipt.post_id, 'url': 'https://example.org/@test/accepted',
                })

            publisher = MastodonPublisher(
                'https://example.org', 'test-token', transport=httpx.MockTransport(accept),
            )
            publisher.publish(job['text'], job['idempotency_key'])
            os._exit(23)
        """)
        result = subprocess.run(
            [sys.executable, "-c", code, str(database.DB_PATH)],
            cwd=Path(__file__).resolve().parents[1],
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode, 23, result.stderr)
        self.make_due()
        with patch("app.worker.get_publisher") as lookup:
            self.assertFalse(run_once())
        lookup.assert_not_called()
        self.assertEqual(self.row("SELECT status FROM publish_jobs")[0], "needs_reconciliation")
        self.assertEqual(self.row("SELECT COUNT(*) FROM mock_publications")[0], 1)

    def test_configuration_block_after_four_provider_failures_is_delayed(self):
        now = datetime.now(timezone.utc).isoformat()
        with database.connect_db() as connection:
            with connection:
                connection.executemany(
                    """
                    INSERT INTO publish_attempts (job_id, lease_token, started_at, outcome)
                    VALUES (1, 'previous-attempt', ?, 'failed')
                    """,
                    [(now,)] * 4,
                )
        with patch("app.worker.get_publisher", side_effect=ConfigurationError("Missing token.")):
            self.assertTrue(run_once())
            self.assertFalse(run_once())
        self.assertEqual(self.row("SELECT status FROM publish_jobs")[0], "blocked_configuration")
        self.assertIsNotNone(self.row("SELECT next_attempt_at FROM job_retry_state"))

    def test_mastodon_crash_after_acceptance_requires_reconciliation(self):
        self.use_mastodon()
        job = claim_due_job()
        self.assertTrue(mark_dispatch_started(job))
        accepted = Mock(return_value=httpx.Response(
            200, json={"id": "accepted", "url": "https://example.org/@test/accepted"},
        ))
        publisher = MastodonPublisher(
            "https://example.org", "test-token", transport=httpx.MockTransport(accepted),
        )
        result = publisher.publish(job["text"], job["idempotency_key"])
        self.make_due()

        with patch("app.worker.get_publisher") as lookup:
            self.assertFalse(run_once())
        lookup.assert_not_called()
        self.assertEqual(accepted.call_count, 1)
        self.assertEqual(self.row("SELECT status FROM publish_jobs")[0], "needs_reconciliation")

        future = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()
        with self.assertRaises(RuntimeError):
            insert_job(1, future)

        reconciliation = reconcile_job(
            1, "published", result.post_id, result.url,
            verification=verified_publication_for_repository_test(1, result.post_id, result.url),
        )
        self.assertEqual(reconcile_job(1, "published", result.post_id, result.url), reconciliation)
        self.assertEqual(self.row("SELECT status FROM publish_jobs")[0], "published")
        self.assertEqual(self.row("SELECT outcome FROM publish_attempts")[0], "success")
        self.assertEqual(
            self.row("SELECT status FROM variants")[0],
            "published",
        )

    def test_interruption_before_dispatch_can_be_recovered(self):
        self.use_mastodon()
        self.assertIsNotNone(claim_due_job())
        self.make_due()
        self.assertIsNotNone(claim_due_job())
        self.assertEqual(self.row("SELECT status FROM publish_jobs")[0], "processing")

    def test_configuration_outage_pauses_then_recovers_with_original_job(self):
        original_key = self.row("SELECT idempotency_key FROM publish_jobs")[0]
        for _ in range(5):
            with patch("app.worker.get_publisher", side_effect=ConfigurationError("Missing token.")):
                self.assertTrue(run_once())
            self.assertEqual(self.row("SELECT status FROM publish_jobs")[0], "blocked_configuration")
            self.assertEqual(self.row(
                "SELECT COUNT(*) FROM publish_attempts WHERE dispatch_started_at IS NOT NULL"
            )[0], 0)
            self.make_due()

        with patch("app.worker.get_publisher") as lookup:
            self.assertFalse(run_once())
        lookup.assert_not_called()
        self.assertEqual(self.row("SELECT COUNT(*) FROM job_retry_state")[0], 0)
        resume_blocked_job(1)
        with patch("app.worker.get_publisher", return_value=MockXPublisher()):
            self.assertTrue(run_once())
        self.assertEqual(self.row("SELECT status FROM publish_jobs")[0], "published")
        self.assertEqual(self.row("SELECT idempotency_key FROM publish_jobs")[0], original_key)
        self.assertEqual(self.row("SELECT COUNT(*) FROM job_retry_resets")[0], 1)

    def test_long_retry_after_is_persisted_and_survives_old_attempt_time(self):
        publisher = Mock()
        publisher.publish.side_effect = RetryablePublishError(
            "Mastodon returned HTTP 429.", 7200, status_code=429,
        )
        before = datetime.now(timezone.utc)
        with patch("app.worker.get_publisher", return_value=publisher):
            self.assertTrue(run_once())
        retry_at, safe = self.row("SELECT next_attempt_at, safe_to_retry FROM job_retry_state")
        self.assertGreaterEqual(datetime.fromisoformat(retry_at), before + timedelta(seconds=7200))
        self.assertEqual(safe, 1)
        self.assertIn("HTTP 429", self.row("SELECT error FROM publish_attempts")[0])
        old = (before - timedelta(hours=1)).isoformat()
        self.execute("UPDATE publish_attempts SET started_at = ?", (old,))
        self.make_due()
        self.assertIsNotNone(claim_due_job())

    def test_read_timeout_requires_reconciliation(self):
        self.use_mastodon()

        def respond(request):
            raise httpx.ReadTimeout("Contains private provider diagnostics", request=request)

        publisher = MastodonPublisher(
            "https://example.org", "test-token", transport=httpx.MockTransport(respond),
        )
        with patch("app.worker.get_publisher", return_value=publisher):
            self.assertTrue(run_once())
        self.assertEqual(self.row("SELECT status FROM publish_jobs")[0], "needs_reconciliation")
        self.assertNotIn("private provider diagnostics", self.row("SELECT error FROM publish_attempts")[0])

    def test_server_error_is_ambiguous_and_auth_error_is_configuration(self):
        for status, error_type in ((503, AmbiguousPublishError), (401, ConfigurationError)):
            with self.subTest(status=status):
                publisher = MastodonPublisher(
                    "https://example.org", "test-token",
                    transport=httpx.MockTransport(lambda request: httpx.Response(status)),
                )
                with self.assertRaises(error_type) as caught:
                    publisher.publish("A draft.", "key")
                self.assertEqual(caught.exception.status_code, status)

    def test_failed_job_blocks_new_slot_until_reconciled(self):
        job = claim_due_job()
        finish_attempt(job, "failed", error="Provider rejected the content.")
        future = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()
        with self.assertRaises(RuntimeError):
            insert_job(1, future)
        reconcile_job(1, "not_published")
        replacement = insert_job(1, future)
        self.assertNotEqual(replacement["idempotency_key"], job["idempotency_key"])

    def test_errors_are_bounded_and_redacted(self):
        detail = public_error_details(PublishError(
            "Bearer private-value access_token=second-value " + "detail " * 200,
            status_code=422,
        ))
        self.assertLessEqual(len(detail), 500)
        self.assertIn("HTTP 422", detail)
        self.assertNotIn("private-value", detail)
        self.assertNotIn("second-value", detail)

    def test_wal_busy_timeout_and_transaction_lock_retry(self):
        with database.connect_db() as holder, database.connect_db() as contender:
            self.assertEqual(holder.execute("PRAGMA journal_mode").fetchone()[0], "wal")
            self.assertEqual(holder.execute("PRAGMA busy_timeout").fetchone()[0], 5000)
            database.begin_immediate(holder)
            contender.execute("PRAGMA busy_timeout = 1")
            with patch("app.database.time.sleep", side_effect=lambda delay: holder.rollback()) as wait:
                database.begin_immediate(contender)
            self.assertEqual(wait.call_count, 1)
            self.assertTrue(contender.in_transaction)

    def test_existing_schema_migration_preserves_unfinished_dispatch(self):
        job = claim_due_job()
        self.execute("ALTER TABLE publish_attempts DROP COLUMN dispatch_started_at")
        self.execute("ALTER TABLE publish_attempts DROP COLUMN failure_kind")
        self.execute("ALTER TABLE job_retry_state DROP COLUMN safe_to_retry")
        self.execute("DROP TABLE schema_migrations")
        database.init_db()
        self.assertEqual(self.row(
            "SELECT started_at = dispatch_started_at FROM publish_attempts WHERE id = ?",
            (job["attempt_id"],),
        )[0], 1)
        self.assertEqual(self.row("SELECT text FROM publish_jobs")[0], "Sample draft.")

    def test_placeholder_token_is_rejected(self):
        with patch("app.config.dotenv_values", return_value={}), patch.dict(os.environ, {
            "MASTODON_BASE_URL": "https://example.org",
            "MASTODON_ACCESS_TOKEN": "REPLACE_WITH_MASTODON_ACCESS_TOKEN",
        }):
            with self.assertRaises(ConfigurationError):
                load_mastodon_settings()

    def test_stop_flag_prevents_new_claim_and_finishes_active_attempt(self):
        stop = Event()
        stop.set()
        self.assertFalse(run_once(stop))
        self.assertEqual(self.row("SELECT COUNT(*) FROM publish_attempts")[0], 0)
        stop.clear()

        def publish(text, key):
            stop.set()
            return PublishResult("done", "/mock-publications/done")

        publisher = Mock()
        publisher.publish.side_effect = publish
        with patch("app.worker.get_publisher", return_value=publisher):
            self.assertTrue(run_once(stop))
        self.assertEqual(self.row("SELECT status FROM publish_jobs")[0], "published")

    def test_worker_handles_termination_signal_cooperatively(self):
        handlers = {}

        def register(signum, handler):
            handlers[signum] = handler

        def iteration(stop):
            handlers[signal.SIGTERM](signal.SIGTERM, None)
            return True

        with patch("app.worker.signal.signal", side_effect=register), patch(
            "app.worker.run_once", side_effect=iteration,
        ) as run:
            worker_main()
        self.assertEqual(run.call_count, 1)

    def test_never_dispatched_configuration_block_cannot_be_published(self):
        job = claim_due_job()
        finish_attempt(
            job,
            "failed",
            failure_state="blocked_configuration",
            failure_kind="configuration",
        )

        with self.assertRaisesRegex(
            RuntimeError,
            "Configuration-blocked jobs",
        ):
            reconcile_job(
                1,
                "published",
                "123",
                "https://example.org/@test/123",
            )

        self.assertEqual(
            self.row("SELECT status FROM publish_jobs")[0],
            "blocked_configuration",
        )
        self.assertEqual(
            self.row("SELECT COUNT(*) FROM job_reconciliations")[0],
            0,
        )

        reconcile_job(1, "not_published")
        self.assertEqual(
            self.row("SELECT status FROM publish_jobs")[0],
            "reconciled",
        )


    def test_failed_attempt_requires_dispatch_for_published_resolution(self):
        job = claim_due_job()
        finish_attempt(job, "failed")

        with self.assertRaisesRegex(
            RuntimeError,
            "requires a dispatched attempt",
        ):
            reconcile_job(
                1,
                "published",
                "123",
                "https://example.org/@test/123",
            )

        self.assertEqual(
            self.row("SELECT status FROM publish_jobs")[0],
            "failed",
        )
        self.assertEqual(
            self.row("SELECT outcome FROM publish_attempts")[0],
            "failed",
        )


class HttpRegressionTests(DatabaseFixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.client = httpx.AsyncClient(
            auth=TEST_AUTH,
            transport=httpx.ASGITransport(app=app), base_url="http://testserver",
        )
        self.addAsyncCleanup(self.client.aclose)

    async def test_unapproved_schedule_and_blank_inputs_return_4xx(self):
        self.execute("UPDATE variants SET status = 'draft'")
        future = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()
        response = await self.client.post("/variants/1/schedule", json={"scheduled_at": future})
        self.assertEqual(response.status_code, 409)
        self.assertIn("approved", response.json()["detail"])
        for path, method, payload in (
            ("/posts", "POST", {"markdown": "   "}),
            ("/variants/1", "PATCH", {"text": "   "}),
        ):
            response = await self.client.request(method, path, json=payload)
            self.assertEqual(response.status_code, 422)

    async def test_invalid_generation_returns_422_without_saving(self):
        with patch("app.services.variants.generate_variants", return_value=[{
            "platform": "mock_x", "text": "x" * 281,
        }]):
            response = await self.client.post("/posts/1/variants")
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json()["detail"]["platform"], "mock_x")
        self.assertEqual(self.row("SELECT COUNT(*) FROM variants")[0], 1)

    async def test_history_uses_public_columns_filters_and_pagination(self):
        with database.connect_db() as connection:
            with connection:
                connection.executemany(
                    """
                    INSERT INTO publish_attempts (job_id, lease_token, started_at, outcome)
                    VALUES (1, 'private-lease-token', ?, 'failed')
                    """,
                    [(datetime.now(timezone.utc).isoformat(),) for _ in range(51)],
                )
        response = await self.client.get("/publish-history")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 50)
        self.assertNotIn("lease_token", response.json()[0])
        self.assertNotIn("dispatch_started_at", response.json()[0])
        response = await self.client.get("/publish-history?limit=2&offset=1&job_id=1&outcome=failed")
        self.assertEqual([row["id"] for row in response.json()], [50, 49])
        self.assertEqual((await self.client.get("/publish-history?outcome=success")).json(), [])
        self.assertEqual((await self.client.get("/publish-history?limit=101")).status_code, 422)

    async def test_reconciliation_api_blocks_blind_rescheduling(self):
        job = claim_due_job()
        finish_attempt(job, "failed", failure_state="needs_reconciliation")
        future = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()
        response = await self.client.post("/variants/1/schedule", json={"scheduled_at": future})
        self.assertEqual(response.status_code, 409)
        response = await self.client.post("/publish-jobs/1/reconcile", json={"resolution": "published"})
        self.assertEqual(response.status_code, 422)
        response = await self.client.post("/publish-jobs/1/reconcile", json={"resolution": "not_published"})
        self.assertEqual(response.status_code, 200)
        response = await self.client.post("/variants/1/schedule", json={"scheduled_at": future})
        self.assertEqual(response.status_code, 201)

    async def test_posts_listing_is_paginated_and_uses_previews(self):
        response = await self.client.post(
            "/posts",
            json={"markdown": "Second article"},
        )
        self.assertEqual(response.status_code, 201)
        new_id = response.json()["id"]

        response = await self.client.get("/posts?limit=1")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            [{
                "id": new_id,
                "source_url": None,
                "preview": "Second article",
            }],
        )

        response = await self.client.get("/posts?limit=1&offset=1")
        self.assertEqual(response.json()[0]["id"], 1)

        response = await self.client.get("/posts?limit=101")
        self.assertEqual(response.status_code, 422)

        response = await self.client.get("/posts?offset=-1")
        self.assertEqual(response.status_code, 422)

    async def test_job_listing_supports_filters_and_pagination(self):
        response = await self.client.get("/publish-jobs?limit=1")
        self.assertEqual(response.status_code, 200)

        jobs = response.json()
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["id"], 1)
        self.assertEqual(jobs[0]["post_id"], 1)
        self.assertEqual(jobs[0]["status"], "pending")
        self.assertEqual(jobs[0]["adapter"], "mock_x")
        self.assertIsNone(jobs[0]["next_attempt_at"])
        self.assertNotIn("idempotency_key", jobs[0])
        self.assertNotIn("lease_token", jobs[0])

        for query in (
            "status=published",
            "platform=mastodon",
            "limit=1&offset=1",
        ):
            response = await self.client.get(f"/publish-jobs?{query}")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json(), [])

        self.execute(
            "UPDATE publish_jobs SET status = 'needs_reconciliation'"
        )
        response = await self.client.get(
            "/publish-jobs?status=needs_reconciliation&platform=mock_x"
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()[0]["id"], 1)

        for query in (
            "limit=101",
            "offset=-1",
            "status=unknown",
            "platform=unknown",
        ):
            response = await self.client.get(f"/publish-jobs?{query}")
            self.assertEqual(response.status_code, 422)

    async def test_health_does_not_require_database(self):
        with patch("app.routes.health.connect_db") as connect:
            response = await self.client.get("/health")

        connect.assert_not_called()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"status": "ok"})

    async def test_readiness_accepts_initialized_database(self):
        response = await self.client.get("/ready")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"status": "ready"})

    async def test_readiness_hides_database_failure_details(self):
        with patch(
            "app.routes.health.connect_db",
            side_effect=sqlite3.OperationalError("private database details"),
        ):
            response = await self.client.get("/ready")

        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json(), {"status": "unavailable"})
        self.assertNotIn("private database details", response.text)

    async def test_worker_health_accepts_recent_heartbeat(self):
        record_heartbeat("http-worker")

        response = await self.client.get("/worker-health")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"status": "active"})

    async def test_worker_health_reports_missing_heartbeat(self):
        response = await self.client.get("/worker-health")

        self.assertEqual(response.status_code, 503)
        self.assertEqual(
            response.json(),
            {"status": "no_recent_heartbeat"},
        )

    async def test_worker_health_hides_database_failure_details(self):
        with patch(
            "app.routes.health.has_active_worker",
            side_effect=sqlite3.OperationalError("private database details"),
        ):
            response = await self.client.get("/worker-health")

        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json(), {"status": "unavailable"})

    async def test_publish_summary_counts_jobs_and_attention(self):
        response = await self.client.get("/publish-summary")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["total"], 1)
        self.assertEqual(response.json()["by_status"]["pending"], 1)
        self.assertEqual(response.json()["needs_attention"], 0)

        self.execute(
            """
            INSERT INTO publish_jobs (
                variant_id, scheduled_at, platform,
                text, idempotency_key, status
            ) VALUES (
                1, '2030-01-01T00:00:00+00:00', 'mock_x',
                'Another job.', 'summary-test-key', 'failed'
            )
            """
        )

        response = await self.client.get("/publish-summary")
        self.assertEqual(response.json()["total"], 2)
        self.assertEqual(response.json()["by_status"]["failed"], 1)
        self.assertEqual(response.json()["needs_attention"], 1)

        self.execute(
            """
            UPDATE publish_jobs
            SET status = 'needs_reconciliation'
            WHERE id = 1
            """
        )

        response = await self.client.get("/publish-summary")
        self.assertEqual(
            response.json(),
            {
                "total": 2,
                "by_status": {
                    "pending": 0,
                    "processing": 0,
                    "published": 0,
                    "failed": 1,
                    "needs_reconciliation": 1,
                    "blocked_configuration": 0,
                    "reconciled": 0,
                },
                "needs_attention": 2,
            },
        )

    async def test_publish_summary_handles_empty_database(self):
        self.execute("DELETE FROM publish_jobs")

        response = await self.client.get("/publish-summary")

        self.assertEqual(response.status_code, 200)
        summary = response.json()
        self.assertEqual(summary["total"], 0)
        self.assertEqual(summary["needs_attention"], 0)
        self.assertTrue(
            all(count == 0 for count in summary["by_status"].values())
        )

    async def test_request_ids_are_valid_and_unique(self):
        first = await self.client.get("/health")
        second = await self.client.get("/health")

        first_id = first.headers["x-request-id"]
        second_id = second.headers["x-request-id"]

        self.assertEqual(UUID(first_id).version, 4)
        self.assertEqual(UUID(second_id).version, 4)
        self.assertNotEqual(first_id, second_id)

    async def test_validation_errors_include_request_id(self):
        response = await self.client.post(
            "/posts",
            json={"markdown": "   "},
        )

        self.assertEqual(response.status_code, 422)
        self.assertEqual(
            UUID(response.headers["x-request-id"]).version,
            4,
        )

    async def test_request_logs_exclude_credentials_and_query(self):
        with self.assertLogs("studio.requests", level="INFO") as captured:
            response = await self.client.get(
                "/health?access_token=private-query-value",
                headers={"Authorization": "Bearer private-header-value"},
            )

        record = json.loads(captured.records[-1].getMessage())

        self.assertEqual(record["event"], "http_request")
        self.assertEqual(
            record["request_id"],
            response.headers["x-request-id"],
        )
        self.assertEqual(record["route"], "/health")
        self.assertEqual(record["status"], 200)
        self.assertGreaterEqual(record["duration_ms"], 0)

        serialized = json.dumps(record)
        self.assertNotIn("private-query-value", serialized)
        self.assertNotIn("private-header-value", serialized)

    def _http_connected_account(self, provider_id="123"):
            return save_account(
            "https://account.example",
            provider_id,
            "demo-user",
            "dummy-http-token",
            cipher=TokenCipher(bytes(range(32))),
        )

    async def test_schedule_api_saves_selected_account(self):
        self.execute("DELETE FROM publish_jobs")
        account = self._http_connected_account()
        self.execute("UPDATE variants SET platform = 'mastodon' WHERE id = 1")
        future = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()

        with patch.dict(os.environ, {"PUBLISHER_MASTODON": "mastodon"}):
            response = await self.client.post(
                "/variants/1/schedule",
                json={
                    "scheduled_at": future,
                    "account_id": account["id"],
                },
            )

        self.assertEqual(response.status_code, 201)
        job = response.json()
        self.assertEqual(job["account_id"], account["id"])
        self.assertEqual(job["adapter"], "mastodon")
        self.assertNotIn("dummy-http-token", response.text)
        self.assertEqual(
            self.row(
                "SELECT account_id FROM publish_jobs WHERE id = ?",
                (job["id"],),
            )[0],
            account["id"],
        )

    async def test_schedule_api_rejects_invalid_account_id_types(self):
        future = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()

        for account_id in (0, -1, True, "1", 1.5):
            with self.subTest(account_id=account_id):
                response = await self.client.post(
                    "/variants/1/schedule",
                    json={
                        "scheduled_at": future,
                        "account_id": account_id,
                    },
                )
                self.assertEqual(response.status_code, 422)

    async def test_schedule_api_cannot_change_account_for_existing_slot(self):
        self.execute("DELETE FROM publish_jobs")
        account = self._http_connected_account()
        other = self._http_connected_account("456")
        self.execute("UPDATE variants SET platform = 'mastodon' WHERE id = 1")
        future = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()

        with patch.dict(os.environ, {"PUBLISHER_MASTODON": "mastodon"}):
            first = await self.client.post(
                "/variants/1/schedule",
                json={
                    "scheduled_at": future,
                    "account_id": account["id"],
                },
            )
            self.assertEqual(first.status_code, 201)

            for account_id in (None, other["id"]):
                response = await self.client.post(
                    "/variants/1/schedule",
                    json={
                        "scheduled_at": future,
                        "account_id": account_id,
                    },
                )
                self.assertEqual(response.status_code, 409)

        self.assertEqual(
            self.row("SELECT COUNT(*) FROM publish_jobs")[0],
            1,
        )

    async def test_schedule_api_rejects_missing_account_and_mock_bindings(self):
        self.execute("DELETE FROM publish_jobs")
        account = self._http_connected_account()
        future = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()

        for platform, adapter, account_id, expected in (
            ("mock_x", "mock_x", account["id"], 422),
            ("mastodon", "mock_x", account["id"], 422),
            ("mastodon", "mastodon", 999, 404),
        ):
            with self.subTest(platform=platform, adapter=adapter):
                self.execute(
                    "UPDATE variants SET platform = ? WHERE id = 1",
                    (platform,),
                )
                with patch.dict(os.environ, {
                    "PUBLISHER_MOCK_X": "mock_x",
                    "PUBLISHER_MASTODON": adapter,
                }):
                    response = await self.client.post(
                        "/variants/1/schedule",
                        json={
                            "scheduled_at": future,
                            "account_id": account_id,
                        },
                    )

                self.assertEqual(response.status_code, expected)

        self.assertEqual(
            self.row("SELECT COUNT(*) FROM publish_jobs")[0],
            0,
        )

    async def test_schedule_api_rejects_inactive_account(self):
        self.execute("DELETE FROM publish_jobs")
        account = self._http_connected_account()
        self.execute(
            "UPDATE variants SET platform = 'mastodon' WHERE id = 1"
        )
        self.execute(
            """
            UPDATE connected_accounts
            SET connection_status = 'revocation_pending'
            WHERE id = ?
            """,
            (account["id"],),
        )
        future = (
            datetime.now(timezone.utc) + timedelta(minutes=5)
        ).isoformat()

        with patch.dict(os.environ, {"PUBLISHER_MASTODON": "mastodon"}):
            response = await self.client.post(
                "/variants/1/schedule",
                json={
                    "scheduled_at": future,
                    "account_id": account["id"],
                },
            )

        self.assertEqual(response.status_code, 409)
        self.assertEqual(
            self.row("SELECT COUNT(*) FROM publish_jobs")[0],
            0,
        )

class WorkerHeartbeatTests(DatabaseFixture, unittest.TestCase):
    def test_no_heartbeat_means_no_active_worker(self):
        self.assertFalse(has_active_worker())

    def test_recent_heartbeat_marks_worker_active(self):
        with patch("app.repositories.heartbeats.time.time", return_value=1000):
            record_heartbeat("worker-one")
            self.assertTrue(has_active_worker())

    def test_stale_heartbeat_does_not_mark_worker_active(self):
        with patch("app.repositories.heartbeats.time.time", return_value=1000):
            record_heartbeat("worker-one")

        with patch("app.repositories.heartbeats.time.time", return_value=1061):
            self.assertFalse(has_active_worker())

    def test_stopping_one_worker_preserves_another(self):
        with patch("app.repositories.heartbeats.time.time", return_value=1000):
            record_heartbeat("worker-one")
            record_heartbeat("worker-two")

            remove_heartbeat("worker-one")
            self.assertTrue(has_active_worker())

            remove_heartbeat("worker-two")
            self.assertFalse(has_active_worker())
