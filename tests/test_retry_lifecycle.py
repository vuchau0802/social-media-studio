import unittest
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import httpx
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app import database
from app.config import MastodonOAuthSettings
from app.publishers.errors import ConfigurationError, UnpublishedConfigurationError
from app.publishers.mock import MockXPublisher
from app.repositories.accounts import (
    AccountLifecycleConflict, begin_account_revocation, find_account,
    finish_account_revocation, load_account_token, save_account,
)
from app.repositories.jobs import insert_job, resume_blocked_job
from app.repositories.posts import insert_post
from app.repositories.revocation_retries import (
    RevocationRetryBlocked, fail_revocation, resume_account_revocation,
    claim_revocation_retry,
)
from app.repositories.variants import insert_variants
from app.repositories.worker import claim_due_job, finish_attempt, mark_dispatch_started
from app.security.token_cipher import TokenCipher
from app.services.account_revocation import AccountRevocationError, revoke_connected_account
from app.worker import run_once
from auth_support import app, TEST_AUTH


class LifecycleFixture:
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(setattr, database, "DB_PATH", database.DB_PATH)
        database.DB_PATH = Path(directory.name) / "lifecycle.db"
        database.init_db()
        post = insert_post("Reliable publishing.")
        self.variant_id = insert_variants(post, [{"platform": "mock_x", "text": "Reliable publishing."}])[0]["id"]
        self.execute("UPDATE variants SET status = 'approved'")
        with patch("app.repositories.jobs.resolve_publisher", return_value="mock_x"):
            self.job = insert_job(self.variant_id, self.past())
        self.cipher = TokenCipher(AESGCM.generate_key(bit_length=256))
        self.account = save_account("https://example.social", "123", "demo", "dummy-access-token", cipher=self.cipher)
        self.settings = MastodonOAuthSettings(
            "https://example.social", "dummy-client", "dummy-client-secret",
            "http://127.0.0.1:8002/oauth/mastodon/callback",
        )
        self.requests = []

    def past(self, minutes=1):
        return (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat(timespec="microseconds")

    def execute(self, sql, parameters=()):
        with database.connect_db() as connection:
            with connection:
                connection.execute(sql, parameters)

    def row(self, sql, parameters=()):
        with database.connect_db() as connection:
            return connection.execute(sql, parameters).fetchone()

    def due(self):
        self.execute("UPDATE job_retry_state SET next_attempt_at = ?", (self.past(),))

    def block_job(self):
        with patch("app.worker.get_publisher", side_effect=ConfigurationError("Configuration unavailable.")):
            for _ in range(5):
                self.assertTrue(run_once())
                self.due()

    def revoke(self, status=503, headers=None):
        def provider(request):
            self.requests.append(request)
            return httpx.Response(status, headers=headers or {}, text="private-provider-body")
        with patch("app.services.account_revocation.load_mastodon_oauth_settings", return_value=self.settings), patch(
            "app.services.account_revocation.load_token_cipher", return_value=self.cipher,
        ):
            return revoke_connected_account(self.account["id"], transport=httpx.MockTransport(provider))

    def revocation_due(self):
        self.execute("UPDATE account_revocation_retries SET next_attempt_at = ?", (self.past(),))


class ConfigurationRetryLifecycleTests(LifecycleFixture, unittest.TestCase):
    def test_infrastructure_retry_cannot_persist_safe_window_bypass(self):
        job = claim_due_job()
        finish_attempt(job, "failed", retry_after_seconds=30, safe_to_retry=True, failure_kind="infrastructure")
        self.assertEqual(self.row("SELECT safe_to_retry FROM job_retry_state")[0], 0)
        self.execute("UPDATE publish_attempts SET started_at = ?", (self.past(31),))
        self.due()
        self.assertIsNone(claim_due_job())
        self.assertEqual(self.row("SELECT status FROM publish_jobs")[0], "blocked_configuration")

    def test_mock_reconciliation_cannot_override_no_publication_evidence(self):
        job = claim_due_job()
        self.assertTrue(mark_dispatch_started(job))
        finish_attempt(job, "failed", publication_excluded=True)
        from app.repositories.jobs import reconcile_job
        with self.assertRaisesRegex(RuntimeError, "no-publication"):
            reconcile_job(job["id"], "published", "123", "/mock-publications/123")
        self.assertEqual(self.row("SELECT outcome FROM publish_attempts")[0], "failed")

    def test_five_failures_pause_persistently_without_growing_attempt_history(self):
        self.block_job()
        database.init_db()
        with patch("app.worker.get_publisher") as factory:
            for _ in range(3):
                self.assertFalse(run_once())
            factory.assert_not_called()
        self.assertEqual(self.row("SELECT COUNT(*) FROM publish_attempts")[0], 5)
        self.assertEqual(self.row("SELECT status FROM publish_jobs")[0], "blocked_configuration")
        self.assertEqual(self.row("SELECT COUNT(*) FROM job_retry_state")[0], 0)

    def test_configuration_backoff_increases_and_blocks_early_claims(self):
        with patch("app.worker.get_publisher", side_effect=ConfigurationError("Missing settings.")):
            for delay in (30, 60, 120, 240):
                self.assertTrue(run_once())
                retry_at, finished = self.row(
                    "SELECT next_attempt_at, finished_at FROM job_retry_state "
                    "JOIN publish_attempts ON publish_attempts.job_id = job_retry_state.job_id ORDER BY id DESC LIMIT 1"
                )
                self.assertEqual((datetime.fromisoformat(retry_at) - datetime.fromisoformat(finished)).total_seconds(), delay)
                self.assertFalse(run_once())
                self.due()

    def test_elapsed_configuration_window_pauses_even_with_safe_retry_flag(self):
        with patch("app.worker.get_publisher", side_effect=ConfigurationError("Missing settings.")):
            self.assertTrue(run_once())
        self.execute("UPDATE publish_attempts SET started_at = ?", (self.past(31),))
        self.due()
        self.assertIsNone(claim_due_job())
        self.assertEqual(self.row("SELECT COUNT(*) FROM publish_attempts")[0], 1)
        self.assertEqual(self.row("SELECT COUNT(*) FROM job_retry_state")[0], 0)

    def test_pre_dispatch_infrastructure_failures_are_also_bounded_and_redacted(self):
        with patch("app.worker.get_publisher", side_effect=RuntimeError("private-infrastructure-detail")):
            for _ in range(5):
                self.assertTrue(run_once())
                self.due()
        self.assertFalse(run_once())
        self.assertNotIn("private-infrastructure-detail", self.row("SELECT error FROM publish_attempts")[0])
        self.assertEqual(self.row("SELECT COUNT(*) FROM publish_attempts WHERE failure_kind = 'infrastructure'")[0], 5)

    def test_explicit_resume_reuses_job_key_and_audits_new_cycle(self):
        self.block_job()
        result = resume_blocked_job(self.job["id"])
        self.assertEqual(result["idempotency_key"], self.job["idempotency_key"])
        self.assertEqual(self.row("SELECT after_attempt_id FROM job_retry_resets")[0], 5)
        with patch("app.worker.get_publisher", return_value=MockXPublisher()):
            self.assertTrue(run_once())
        self.assertEqual(self.row("SELECT status FROM publish_jobs")[0], "published")
        self.assertEqual(self.row("SELECT COUNT(*) FROM mock_publications")[0], 1)

    def test_scheduled_retry_cannot_be_reset_to_skip_backoff(self):
        with patch("app.worker.get_publisher", side_effect=ConfigurationError("Missing settings.")):
            run_once()
        with self.assertRaises(RuntimeError):
            resume_blocked_job(self.job["id"])
        self.assertEqual(self.row("SELECT COUNT(*) FROM job_retry_resets")[0], 0)

    def test_stale_worker_cannot_overwrite_new_retry_state(self):
        first = claim_due_job()
        self.execute("UPDATE job_leases SET expires_at = ?", (self.past(),))
        current = claim_due_job()
        self.assertFalse(finish_attempt(first, "failed", retry_after_seconds=30,
                                       failure_kind="configuration", failure_state="blocked_configuration"))
        self.assertTrue(finish_attempt(current, "failed", retry_after_seconds=30,
                                      failure_kind="configuration", failure_state="blocked_configuration"))
        self.assertEqual(self.row("SELECT COUNT(*) FROM job_retry_state")[0], 1)

    def test_unresolved_mastodon_dispatch_cannot_be_resumed(self):
        self.execute("UPDATE job_publishers SET adapter = 'mastodon'")
        job = claim_due_job()
        self.assertTrue(mark_dispatch_started(job))
        finish_attempt(job, "failed", failure_state="needs_reconciliation", failure_kind="ambiguous")
        self.execute("UPDATE publish_jobs SET status = 'blocked_configuration'")
        with self.assertRaises(RuntimeError):
            resume_blocked_job(job["id"])

    def test_crashed_fifth_configuration_attempt_still_consumes_last_slot(self):
        with patch("app.worker.get_publisher", side_effect=ConfigurationError("Missing settings.")):
            for _ in range(4):
                run_once()
                self.due()
        self.assertIsNotNone(claim_due_job())
        self.execute("UPDATE job_leases SET expires_at = ?", (self.past(),))
        self.assertIsNone(claim_due_job())
        self.assertEqual(self.row("SELECT COUNT(*) FROM publish_attempts")[0], 5)
        self.assertEqual(self.row("SELECT status FROM publish_jobs")[0], "blocked_configuration")
        self.assertEqual(self.row("SELECT COUNT(*) FROM job_retry_state")[0], 0)

    def test_definite_mastodon_auth_rejections_stop_at_five_with_same_key(self):
        self.execute("UPDATE job_publishers SET adapter = 'mastodon'")
        publisher = Mock()
        publisher.publish.side_effect = UnpublishedConfigurationError("Authentication rejected.", status_code=401)
        with patch("app.worker.get_publisher", return_value=publisher):
            for _ in range(5):
                self.assertTrue(run_once())
                self.due()
            self.assertFalse(run_once())
        self.assertEqual(publisher.publish.call_count, 5)
        self.assertTrue(all(call.args[1] == self.job["idempotency_key"] for call in publisher.publish.call_args_list))
        self.assertEqual(self.row("SELECT COUNT(*) FROM publish_attempts WHERE publication_excluded = 1")[0], 5)


class RevocationRetryLifecycleTests(LifecycleFixture, unittest.TestCase):
    def test_account_update_failure_rolls_back_the_claim(self):
        with database.connect_db() as connection:
            with connection:
                connection.execute("""CREATE TRIGGER reject_revocation BEFORE UPDATE OF connection_status
                    ON connected_accounts BEGIN SELECT RAISE(ABORT, 'injected failure'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            begin_account_revocation(self.account["id"])
        self.assertEqual(self.row("SELECT connection_status FROM connected_accounts")[0], "active")
        self.assertEqual(self.row("SELECT COUNT(*) FROM account_revocation_retries")[0], 0)
        self.assertEqual(self.row("SELECT COUNT(*) FROM account_revocation_attempts")[0], 0)

    def test_limit_helper_never_commits_its_callers_transaction(self):
        begin_account_revocation(self.account["id"])
        self.execute("UPDATE account_revocation_retries SET attempts = 5, lease_expires_at = ?", (self.past(),))
        with database.connect_db() as connection:
            connection.row_factory = sqlite3.Row
            with self.assertRaisesRegex(RuntimeError, "rollback"):
                with connection:
                    database.begin_immediate(connection)
                    with self.assertRaises(RevocationRetryBlocked):
                        claim_revocation_retry(connection, self.account["id"], datetime.now(timezone.utc))
                    self.assertTrue(connection.in_transaction)
                    raise RuntimeError("rollback")
        self.assertEqual(self.row("SELECT paused FROM account_revocation_retries")[0], 0)
        with self.assertRaises(RevocationRetryBlocked):
            begin_account_revocation(self.account["id"])
        self.assertEqual(self.row("SELECT paused FROM account_revocation_retries")[0], 1)

    def test_late_permanent_failure_pauses_unreplaced_claim(self):
        claim = begin_account_revocation(self.account["id"])
        self.execute("UPDATE account_revocation_retries SET lease_expires_at = ?", (self.past(),))
        self.assertTrue(fail_revocation(claim, failure_kind="provider_rejection", permanent=True))
        self.assertEqual(self.row("SELECT paused, lease_token, lease_expires_at FROM account_revocation_retries"), (1, None, None))
        with self.assertRaises(RevocationRetryBlocked):
            begin_account_revocation(self.account["id"])

    def test_late_permanent_failure_cannot_pause_a_replacement_claim(self):
        first = begin_account_revocation(self.account["id"])
        self.execute("UPDATE account_revocation_retries SET lease_expires_at = ?", (self.past(),))
        current = begin_account_revocation(self.account["id"])
        self.assertFalse(fail_revocation(first, failure_kind="provider_rejection", permanent=True))
        self.assertEqual(self.row("SELECT paused, lease_token FROM account_revocation_retries"), (0, current.attempt_token))

    def test_explicit_resume_cannot_override_long_provider_cooldown(self):
        with self.assertRaises(AccountRevocationError):
            self.revoke(429, {"Retry-After": "7200"})
        self.assertEqual(self.row("SELECT paused FROM account_revocation_retries")[0], 1)
        with self.assertRaises(RevocationRetryBlocked) as caught:
            resume_account_revocation(self.account["id"])
        self.assertEqual(caught.exception.status_code, 429)
        self.assertGreater(caught.exception.retry_after, 3600)
        self.assertEqual(self.row("SELECT COUNT(*) FROM account_revocation_resets")[0], 0)
        self.assertEqual(len(self.requests), 1)

    def test_five_transient_failures_pause_without_more_provider_calls(self):
        for _ in range(5):
            with self.assertRaises(AccountRevocationError):
                self.revoke()
            self.revocation_due()
        database.init_db()
        with self.assertRaises(RevocationRetryBlocked):
            self.revoke(200)
        self.assertEqual(len(self.requests), 5)
        self.assertEqual(self.row("SELECT attempts, paused FROM account_revocation_retries"), (5, 1))
        self.assertTrue(self.row("SELECT encrypted_token FROM connected_accounts")[0])

    def test_rate_limit_delay_is_persisted_and_early_retry_never_sends(self):
        before = datetime.now(timezone.utc)
        with self.assertRaises(AccountRevocationError):
            self.revoke(429, {"Retry-After": "120"})
        next_at = datetime.fromisoformat(self.row("SELECT next_attempt_at FROM account_revocation_retries")[0])
        self.assertGreaterEqual(next_at, before + timedelta(seconds=120))
        with self.assertRaises(RevocationRetryBlocked) as caught:
            self.revoke(200)
        self.assertEqual(caught.exception.status_code, 429)
        self.assertGreater(caught.exception.retry_after, 0)
        self.assertEqual(len(self.requests), 1)

    def test_permanent_rejection_requires_explicit_resume_then_can_finish(self):
        with self.assertRaises(AccountRevocationError):
            self.revoke(403)
        with self.assertRaises(RevocationRetryBlocked):
            self.revoke(200)
        resume_account_revocation(self.account["id"])
        self.assertEqual(self.revoke(200)["connection_status"], "revoked")
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(self.row("SELECT attempts_before FROM account_revocation_resets")[0], 1)

    def test_configuration_failure_pauses_without_contacting_provider(self):
        with patch("app.services.account_revocation.load_mastodon_oauth_settings", side_effect=ConfigurationError("private-config")):
            with self.assertRaises(AccountRevocationError):
                revoke_connected_account(self.account["id"], transport=httpx.MockTransport(lambda _: self.fail("Unexpected send")))
        self.assertEqual(self.row("SELECT attempts, paused FROM account_revocation_retries"), (1, 1))
        resume_account_revocation(self.account["id"])
        self.assertEqual(self.revoke(200)["connection_status"], "revoked")

    def test_elapsed_window_pauses_without_another_send(self):
        with self.assertRaises(AccountRevocationError):
            self.revoke()
        self.execute("UPDATE account_revocation_retries SET first_started_at = ?", (self.past(31),))
        self.revocation_due()
        with self.assertRaises(RevocationRetryBlocked):
            self.revoke(200)
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.row("SELECT paused FROM account_revocation_retries")[0], 1)

    def test_concurrent_revocations_have_one_owner(self):
        def claim(_):
            try:
                return begin_account_revocation(self.account["id"])
            except RevocationRetryBlocked:
                return None
        with ThreadPoolExecutor(max_workers=4) as executor:
            claims = list(executor.map(claim, range(8)))
        self.assertEqual(sum(value is not None for value in claims), 1)
        self.assertEqual(self.row("SELECT attempts FROM account_revocation_retries")[0], 1)

    def test_crashes_consume_slots_and_eventually_pause(self):
        for _ in range(5):
            begin_account_revocation(self.account["id"])
            self.execute("UPDATE account_revocation_retries SET lease_expires_at = ?", (self.past(),))
        with self.assertRaises(RevocationRetryBlocked):
            begin_account_revocation(self.account["id"])
        self.assertEqual(self.row("SELECT COUNT(*) FROM account_revocation_attempts")[0], 5)
        self.assertEqual(self.row("SELECT COUNT(*) FROM account_revocation_attempts WHERE outcome = 'interrupted'")[0], 5)

    def test_stale_revocation_cannot_finish_or_schedule_a_retry(self):
        first = begin_account_revocation(self.account["id"])
        self.execute("UPDATE account_revocation_retries SET lease_expires_at = ?", (self.past(),))
        current = begin_account_revocation(self.account["id"])
        self.assertFalse(fail_revocation(first, failure_kind="infrastructure"))
        with self.assertRaises(AccountLifecycleConflict):
            finish_account_revocation(first)
        self.assertEqual(finish_account_revocation(current)["connection_status"], "revoked")

    def test_resume_cannot_reset_an_active_cycle_or_repeat_a_reset(self):
        with self.assertRaises(AccountRevocationError):
            self.revoke()
        with self.assertRaises(RevocationRetryBlocked):
            resume_account_revocation(self.account["id"])
        self.revocation_due()
        with self.assertRaises(AccountRevocationError):
            self.revoke(403)
        resume_account_revocation(self.account["id"])
        with self.assertRaises(RevocationRetryBlocked):
            resume_account_revocation(self.account["id"])
        self.assertEqual(self.row("SELECT COUNT(*) FROM account_revocation_resets")[0], 1)

    def test_paused_account_stays_disabled_until_revocation_is_confirmed(self):
        with self.assertRaises(AccountRevocationError):
            self.revoke(403)
        with self.assertRaises(AccountLifecycleConflict):
            save_account("https://example.social", "123", "demo", "replacement", cipher=self.cipher)
        with self.assertRaises(LookupError):
            load_account_token(self.account["id"], cipher=self.cipher)
        resume_account_revocation(self.account["id"])
        self.revoke(200)
        save_account("https://example.social", "123", "demo", "replacement", cipher=self.cipher)
        self.assertEqual(load_account_token(self.account["id"], cipher=self.cipher), "replacement")
        self.assertEqual(self.row("SELECT COUNT(*) FROM account_revocation_retries")[0], 0)


class RetryLifecycleHTTPTests(LifecycleFixture, unittest.IsolatedAsyncioTestCase):
    async def test_reconciliation_requires_a_positive_job_id(self):
        for job_id in (0, -1):
            response = await self.client.post(f"/publish-jobs/{job_id}/reconcile", json={"resolution": "not_published"})
            self.assertEqual(response.status_code, 422)

    async def asyncSetUp(self):
        self.client = httpx.AsyncClient(auth=TEST_AUTH, transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8002")
        self.addAsyncCleanup(self.client.aclose)
        setting_patch = patch("app.routes.accounts.load_mastodon_oauth_settings", return_value=self.settings)
        setting_patch.start()
        self.addCleanup(setting_patch.stop)

    async def test_job_resume_requires_authentication_and_preserves_key(self):
        self.block_job()
        path = f"/publish-jobs/{self.job['id']}/resume"
        self.assertEqual((await self.client.post(path, auth=None)).status_code, 401)
        response = await self.client.post(path)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["idempotency_key"], self.job["idempotency_key"])
        self.assertEqual((await self.client.post(path)).status_code, 409)

    async def test_invalid_and_missing_job_resume_ids_are_rejected(self):
        self.assertEqual((await self.client.post("/publish-jobs/0/resume")).status_code, 422)
        self.assertEqual((await self.client.post("/publish-jobs/999/resume")).status_code, 404)
        self.assertEqual((await self.client.post(f"/publish-jobs/{self.job['id']}/resume")).status_code, 409)

    async def test_revocation_resume_requires_origin_and_keeps_account_disabled(self):
        with self.assertRaises(AccountRevocationError):
            self.revoke(403)
        path = f"/accounts/{self.account['id']}/revocation/resume"
        self.assertEqual((await self.client.post(path)).status_code, 403)
        response = await self.client.post(path, headers={"Origin": "http://127.0.0.1:8002"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(find_account(self.account["id"])["connection_status"], "revocation_pending")
        accounts = (await self.client.get("/accounts")).json()
        self.assertFalse(accounts[0]["revocation_paused"])
        self.assertNotIn("lease_token", str(accounts))
        self.assertNotIn("dummy-access-token", str(accounts))

    async def test_early_disconnect_returns_retry_after_without_network_send(self):
        with self.assertRaises(AccountRevocationError):
            self.revoke()
        response = await self.client.post(
            f"/accounts/{self.account['id']}/disconnect", headers={"Origin": "http://127.0.0.1:8002"},
        )
        self.assertEqual(response.status_code, 429)
        self.assertGreater(int(response.headers["retry-after"]), 0)
        self.assertEqual(len(self.requests), 1)
