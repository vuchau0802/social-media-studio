import copy
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from auth_support import app, TEST_AUTH
from app import database
from app.publishers.errors import ConfigurationError
from app.publishers.mastodon import MastodonPublisher
from app.repositories.accounts import save_account
from app.repositories.jobs import insert_job, reconcile_job
from app.repositories.variants import insert_variants
from app.repositories.posts import insert_post
from app.security.token_cipher import TokenCipher


class VerifiedReconciliationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(setattr, database, "DB_PATH", database.DB_PATH)
        database.DB_PATH = Path(directory.name) / "verification.db"
        database.init_db()
        self.account = save_account(
            "https://example.social", "42", "test", "dummy-token",
            cipher=TokenCipher(AESGCM.generate_key(bit_length=256)),
        )
        post_id = insert_post("Sample article.")
        self.text = "Sample caption.\n\n#Blog"
        self.variant_id = insert_variants(post_id, [{"platform": "mastodon", "text": self.text}])[0]["id"]
        self.execute("UPDATE variants SET status = 'approved'")
        now = datetime.now(timezone.utc)
        with patch("app.repositories.jobs.resolve_publisher", return_value="mastodon"):
            self.job = insert_job(self.variant_id, now.isoformat(), account_id=self.account["id"])
        self.execute("UPDATE publish_jobs SET status = 'blocked_configuration'")
        self.execute(
            """INSERT INTO publish_attempts (
                   job_id, lease_token, started_at, finished_at, outcome,
                   dispatch_started_at, publication_excluded, error, failure_kind
               ) VALUES (?, 'test-lease', ?, ?, 'failed', ?, 1, 'Original HTTP 401', 'configuration')""",
            (self.job["id"], (now - timedelta(seconds=15)).isoformat(),
             (now - timedelta(seconds=1)).isoformat(), (now - timedelta(seconds=15)).isoformat()),
        )
        self.url = "https://example.social/@test/123"
        self.owner = {"id": "42"}
        self.status = {
            "id": "123", "url": self.url, "account": {"id": "42"},
            "created_at": (now - timedelta(seconds=5)).isoformat(),
            "visibility": "private", "reblog": None, "in_reply_to_id": None,
        }
        self.source = {"id": "123", "text": self.text, "spoiler_text": ""}
        self.requests = []
        self.provider_status = None
        self.mutation = None
        publisher = MastodonPublisher(
            "https://example.social", "dummy-token", transport=httpx.MockTransport(self.respond),
        )
        replacement = patch("app.services.reconciliation.get_publisher", return_value=publisher)
        self.lookup = replacement.start()
        self.addCleanup(replacement.stop)

    async def asyncSetUp(self):
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver", auth=TEST_AUTH,
        )
        self.addAsyncCleanup(self.client.aclose)

    def execute(self, sql, parameters=()):
        with database.connect_db() as connection:
            with connection:
                connection.execute(sql, parameters)

    def row(self, sql):
        with database.connect_db() as connection:
            return connection.execute(sql).fetchone()

    def respond(self, request):
        self.requests.append(request)
        self.assertEqual(request.method, "GET")
        self.assertEqual(request.url.host, "example.social")
        self.assertEqual(request.headers["Authorization"], "Bearer dummy-token")
        # A write lock here proves provider I/O is outside the reconciliation transaction.
        with database.connect_db() as connection:
            with connection:
                database.begin_immediate(connection)
        if self.mutation:
            mutation, self.mutation = self.mutation, None
            mutation()
        if self.provider_status:
            return httpx.Response(self.provider_status, text="private-provider-diagnostics", headers={"Location": "https://other.example/"})
        if request.url.path.endswith("verify_credentials"):
            return httpx.Response(200, json=self.owner)
        if request.url.path.endswith("/source"):
            return httpx.Response(200, json=self.source)
        return httpx.Response(200, json=self.status)

    async def reconcile(self, **overrides):
        return await self.client.post(
            f"/publish-jobs/{self.job['id']}/reconcile",
            json={"resolution": "published", "provider_post_id": "123", "url": self.url, **overrides},
        )

    async def test_interrupted_dispatch_cannot_match_a_post_hours_later(self):
        old = (datetime.now(timezone.utc) - timedelta(hours=3)).isoformat()
        for finished in (None, datetime.now(timezone.utc).isoformat()):
            with self.subTest(finished=finished):
                self.execute(
                    "UPDATE publish_attempts SET dispatch_started_at = ?, finished_at = ?, outcome = 'interrupted'",
                    (old, finished),
                )
                self.assertEqual((await self.reconcile()).status_code, 409)
                self.assertEqual(self.row("SELECT COUNT(*) FROM job_reconciliations")[0], 0)

    def assert_unchanged(self):
        self.assertEqual(self.row("SELECT status FROM publish_jobs")[0], "blocked_configuration")
        self.assertEqual(self.row("SELECT outcome, publication_excluded FROM publish_attempts ORDER BY id LIMIT 1"), ("failed", 1))
        self.assertEqual(self.row("SELECT COUNT(*) FROM job_reconciliations")[0], 0)

    async def test_verified_publication_overrides_rejection_and_preserves_audit_idempotently(self):
        first = await self.reconcile()
        self.assertEqual(first.status_code, 200)
        self.assertEqual(self.row("SELECT status FROM publish_jobs")[0], "published")
        self.assertEqual(self.row("SELECT status FROM variants")[0], "published")
        self.assertEqual(self.row(
            """SELECT outcome, error, failure_kind, publication_excluded,
                      original_error, original_failure_kind, original_publication_excluded
               FROM publish_attempts"""
        ), ("success", None, None, 0, "Original HTTP 401", "configuration", 1))
        self.assertEqual(first.json()["verification_server"], "https://example.social")
        self.assertEqual(first.json()["verification_account_id"], "42")
        self.assertTrue(first.json()["verification_checked_at"])
        second = await self.reconcile()
        self.assertEqual(second.status_code, 200)
        self.assertEqual(first.json(), second.json())
        self.assertEqual(len(self.requests), 3)
        self.lookup.assert_called_once_with("mastodon", account_id=self.account["id"])
        history = (await self.client.get("/publish-history")).json()[0]
        self.assertIsNone(history["error"])
        self.assertEqual(history["original_error"], "Original HTTP 401")

    async def test_arbitrary_server_url_is_rejected_before_any_provider_call(self):
        response = await self.reconcile(url="https://other.example/@test/123")
        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.requests, [])
        self.assert_unchanged()

    async def test_invalid_status_id_is_rejected_without_provider_call(self):
        response = await self.reconcile(provider_post_id="../123")
        self.assertEqual(response.status_code, 422)
        self.assertEqual(self.requests, [])
        self.assert_unchanged()

    async def test_token_and_status_must_belong_to_selected_account(self):
        for owner, author in (("99", "99"), ("42", "99")):
            self.owner["id"] = owner
            self.status["account"]["id"] = author
            response = await self.reconcile()
            self.assertEqual(response.status_code, 409)
            self.assert_unchanged()

    async def test_content_identity_url_visibility_and_reply_must_match(self):
        original_status, original_source = copy.deepcopy(self.status), copy.deepcopy(self.source)
        cases = (
            ("status", "id", "999"), ("source", "id", "999"),
            ("source", "text", "Different caption."),
            ("status", "url", "https://example.social/@test/999"),
            ("status", "visibility", "public"),
            ("status", "reblog", {"id": "999"}),
            ("status", "in_reply_to_id", "999"),
            ("source", "spoiler_text", "Different warning"),
        )
        for target, field, value in cases:
            with self.subTest(target=target, field=field):
                self.status, self.source = copy.deepcopy(original_status), copy.deepcopy(original_source)
                getattr(self, target)[field] = value
                self.assertEqual((await self.reconcile()).status_code, 409)
                self.assert_unchanged()

    async def test_old_post_with_identical_content_cannot_match_new_dispatch(self):
        self.status["created_at"] = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
        self.assertEqual((await self.reconcile()).status_code, 409)
        self.assert_unchanged()

    async def test_job_change_during_lookup_prevents_reconciliation(self):
        self.mutation = lambda: self.execute("UPDATE publish_jobs SET text = 'Changed snapshot.'")
        response = await self.reconcile()
        self.assertEqual(response.status_code, 409)
        self.assertIn("changed during provider verification", response.text)
        self.assert_unchanged()

    async def test_new_attempt_during_lookup_prevents_reconciliation(self):
        self.mutation = lambda: self.execute(
            """INSERT INTO publish_attempts (job_id, lease_token, started_at, outcome)
               VALUES (?, 'concurrent-lease', ?, 'failed')""",
            (self.job["id"], datetime.now(timezone.utc).isoformat()),
        )
        self.assertEqual((await self.reconcile()).status_code, 409)
        self.assert_unchanged()

    async def test_http_errors_and_redirects_never_change_state_or_leak_details(self):
        for status, expected in ((302, 409), (401, 503), (403, 503), (404, 409), (429, 429), (503, 503)):
            with self.subTest(status=status):
                self.provider_status = status
                self.requests.clear()
                response = await self.reconcile()
                self.assertEqual(response.status_code, expected)
                self.assertEqual(len(self.requests), 1)
                self.assertNotIn("private-provider-diagnostics", response.text)
                self.assert_unchanged()

    async def test_timeout_keeps_reconciliation_pending(self):
        def timeout(request):
            raise httpx.ReadTimeout("private-timeout-details", request=request)

        publisher = MastodonPublisher(
            "https://example.social", "dummy-token",
            transport=httpx.MockTransport(timeout),
        )
        self.lookup.return_value = publisher
        response = await self.reconcile()
        self.assertEqual(response.status_code, 504)
        self.assertNotIn("private-timeout-details", response.text)
        self.assert_unchanged()

    async def test_configuration_error_is_safe(self):
        self.lookup.side_effect = ConfigurationError("private-config-value")
        response = await self.reconcile()
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("private-config-value", response.text)
        self.assertEqual(self.requests, [])
        self.assert_unchanged()

    async def test_never_dispatched_job_cannot_be_marked_published(self):
        self.execute("UPDATE publish_attempts SET dispatch_started_at = NULL")
        response = await self.reconcile()
        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.requests, [])
        self.assert_unchanged()

    async def test_existing_success_is_a_conflict_instead_of_unique_index_error(self):
        now = datetime.now(timezone.utc).isoformat()
        self.execute(
            """INSERT INTO publish_attempts (job_id, lease_token, started_at, dispatch_started_at, outcome)
               VALUES (?, 'previous-success', ?, ?, 'success')""",
            (self.job["id"], now, now),
        )
        response = await self.reconcile()
        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.row("SELECT COUNT(*) FROM job_reconciliations")[0], 0)

    async def test_repository_cannot_accept_unverified_mastodon_positive_resolution(self):
        with self.assertRaisesRegex(RuntimeError, "must be verified"):
            reconcile_job(self.job["id"], "published", "123", self.url)
        self.assert_unchanged()

    async def test_legacy_schema_adds_nullable_audit_and_verification_fields(self):
        self.execute("DROP TABLE schema_migrations")
        for column in ("original_error", "original_failure_kind", "original_publication_excluded"):
            self.execute(f"ALTER TABLE publish_attempts DROP COLUMN {column}")
        for column in ("verification_server", "verification_account_id", "verification_checked_at"):
            self.execute(f"ALTER TABLE job_reconciliations DROP COLUMN {column}")
        database.init_db()
        database.init_db()
        self.assertIsNone(self.row("SELECT original_error FROM publish_attempts")[0])
        self.assertEqual((await self.reconcile()).status_code, 200)
        self.assertEqual(self.row("SELECT original_error FROM publish_attempts")[0], "Original HTTP 401")
