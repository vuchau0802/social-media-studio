import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app import database
from app.config import MastodonOAuthSettings
from auth_support import app, TEST_AUTH
from app.publishers.errors import ConfigurationError
from app.repositories.accounts import find_account, save_account
from app.security.token_cipher import TokenCipher
from app.services.account_revocation import revoke_connected_account


class AccountDisconnectTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)

        original = database.DB_PATH
        self.addCleanup(setattr, database, "DB_PATH", original)
        database.DB_PATH = Path(directory.name) / "disconnect.db"
        database.init_db()

        self.cipher = TokenCipher(AESGCM.generate_key(bit_length=256))
        self.account = save_account(
            "https://example.social",
            "123",
            "demo-user",
            "dummy-access-token",
            cipher=self.cipher,
        )
        self.settings = MastodonOAuthSettings(
            base_url="https://example.social",
            client_id="test-client",
            client_secret="dummy-client-secret",
            redirect_uri="http://127.0.0.1:8002/oauth/mastodon/callback",
        )
        self.requests = []
        self.provider = self.accept

        patches = (
            patch(
                "app.routes.accounts.load_mastodon_oauth_settings",
                return_value=self.settings,
            ),
            patch(
                "app.services.account_revocation.load_mastodon_oauth_settings",
                return_value=self.settings,
            ),
            patch(
                "app.services.account_revocation.load_token_cipher",
                return_value=self.cipher,
            ),
        )
        for replacement in patches:
            replacement.start()
            self.addCleanup(replacement.stop)

        route_patch = patch(
            "app.routes.accounts.revoke_connected_account",
            side_effect=lambda account_id: revoke_connected_account(
                account_id,
                transport=httpx.MockTransport(self.provider),
            ),
        )
        self.revoke_mock = route_patch.start()
        self.addCleanup(route_patch.stop)

    async def asyncSetUp(self):
        self.client = httpx.AsyncClient(
            auth=TEST_AUTH,
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:8002",
        )
        self.addAsyncCleanup(self.client.aclose)

    def accept(self, request):
        self.requests.append(request)
        return httpx.Response(200)

    async def disconnect(self, account_id=None, origin="http://127.0.0.1:8002"):
        account_id = self.account["id"] if account_id is None else account_id
        headers = {"Origin": origin} if origin is not None else {}
        return await self.client.post(
            f"/accounts/{account_id}/disconnect",
            headers=headers,
        )

    async def test_disconnect_returns_public_metadata_and_is_idempotent(self):
        first = await self.disconnect()
        second = await self.disconnect()

        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.json()["connection_status"], "revoked")
        self.assertEqual(first.json(), second.json())
        self.assertEqual(first.headers["cache-control"], "no-store")
        self.assertNotIn("encrypted_token", first.json())
        self.assertNotIn("dummy-access-token", first.text)
        self.assertEqual(len(self.requests), 1)

    async def test_missing_or_foreign_origin_cannot_change_account(self):
        for origin in (None, "null", "https://other.example"):
            with self.subTest(origin=origin):
                response = await self.disconnect(origin=origin)
                self.assertEqual(response.status_code, 403)

        self.revoke_mock.assert_not_called()
        self.assertEqual(
            find_account(self.account["id"])["connection_status"],
            "active",
        )

    async def test_provider_failure_stays_pending_and_can_retry(self):
        def reject(request):
            self.requests.append(request)
            return httpx.Response(503, text="private-provider-details")

        self.provider = reject
        failed = await self.disconnect()

        self.assertEqual(failed.status_code, 502)
        self.assertNotIn("private-provider-details", failed.text)
        self.assertEqual(
            find_account(self.account["id"])["connection_status"],
            "revocation_pending",
        )

        self.provider = self.accept
        early = await self.disconnect()
        self.assertEqual(early.status_code, 429)
        self.assertIn("retry-after", early.headers)
        with database.connect_db() as connection:
            with connection:
                connection.execute(
                    "UPDATE account_revocation_retries SET next_attempt_at = ?",
                    ((datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(),),
                )
        retried = await self.disconnect()

        self.assertEqual(retried.status_code, 200)
        self.assertEqual(retried.json()["connection_status"], "revoked")

    async def test_timeout_returns_safe_error_and_keeps_account_disabled(self):
        def timeout(request):
            raise httpx.ReadTimeout("private-network-details", request=request)

        self.provider = timeout
        response = await self.disconnect()

        self.assertEqual(response.status_code, 504)
        self.assertNotIn("private-network-details", response.text)
        self.assertEqual(
            find_account(self.account["id"])["connection_status"],
            "revocation_pending",
        )

    async def test_missing_account_and_invalid_id_are_rejected(self):
        response = await self.disconnect(account_id=999)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(self.requests, [])

        response = await self.disconnect(account_id=0)
        self.assertEqual(response.status_code, 422)

    async def test_configuration_failure_is_safe(self):
        with patch(
            "app.routes.accounts.load_mastodon_oauth_settings",
            side_effect=ConfigurationError("private-client-secret"),
        ):
            response = await self.disconnect()

        self.assertEqual(response.status_code, 503)
        self.assertNotIn("private-client-secret", response.text)
        self.revoke_mock.assert_not_called()
