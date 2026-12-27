import sqlite3
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import httpx
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app import database
from app.config import MastodonOAuthSettings
from auth_support import app, TEST_AUTH
from app.publishers.errors import ConfigurationError
from app.repositories.oauth_flows import consume_oauth_flow
from app.routes.oauth import OAUTH_COOKIE
from app.security.oauth import pkce_challenge
from app.security.token_cipher import TokenCipher
from app.repositories.accounts import list_accounts
from app.services.oauth import complete_oauth as complete_service
from app.repositories.accounts import list_accounts, save_account

class OAuthRouteTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)

        original = database.DB_PATH
        self.addCleanup(setattr, database, "DB_PATH", original)
        database.DB_PATH = Path(directory.name) / "oauth-routes.db"
        database.init_db()

        self.settings = MastodonOAuthSettings(
            base_url="https://example.social",
            client_id="test-client",
            client_secret="dummy-secret",
            redirect_uri="http://127.0.0.1:8002/oauth/mastodon/callback",
        )
        self.cipher = TokenCipher(AESGCM.generate_key(bit_length=256))

        settings_patch = patch(
            "app.routes.oauth.load_mastodon_oauth_settings",
            return_value=self.settings,
        )
        self.settings_loader = settings_patch.start()
        self.addCleanup(settings_patch.stop)

        cipher_patch = patch(
            "app.routes.oauth.load_token_cipher",
            return_value=self.cipher,
        )
        cipher_patch.start()
        self.addCleanup(cipher_patch.stop)

    async def asyncSetUp(self):
        self.client = httpx.AsyncClient(
            auth=TEST_AUTH,
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:8002",
            follow_redirects=False,
        )
        self.addAsyncCleanup(self.client.aclose)

    async def start(self, origin="http://127.0.0.1:8002"):
        headers = {"Origin": origin} if origin is not None else {}
        return await self.client.post(
            "/oauth/mastodon/start",
            headers=headers,
        )

    async def test_start_redirects_with_pkce_and_browser_cookie(self):
        response = await self.start()

        self.assertEqual(response.status_code, 303)
        location = urlsplit(response.headers["location"])
        query = parse_qs(location.query)

        self.assertEqual(location.scheme, "https")
        self.assertEqual(location.netloc, "example.social")
        self.assertEqual(location.path, "/oauth/authorize")
        self.assertEqual(query["response_type"], ["code"])
        self.assertEqual(query["client_id"], ["test-client"])
        self.assertEqual(query["code_challenge_method"], ["S256"])
        self.assertEqual(
            set(query["scope"][0].split()),
            {"read:accounts", "read:statuses", "write:statuses"},
        )
        self.assertNotIn("dummy-secret", response.headers["location"])

        cookie = response.headers["set-cookie"].lower()
        self.assertIn("httponly", cookie)
        self.assertIn("samesite=lax", cookie)
        self.assertIn("max-age=600", cookie)
        self.assertIn("path=/oauth/mastodon", cookie)
        self.assertEqual(response.headers["cache-control"], "no-store")

        verifier = consume_oauth_flow(
            query["state"][0],
            response.cookies.get(OAUTH_COOKIE),
            self.settings,
            cipher=self.cipher,
        )
        self.assertEqual(
            pkce_challenge(verifier),
            query["code_challenge"][0],
        )

    async def test_missing_or_foreign_origin_is_rejected(self):
        for origin in (None, "null", "https://other.example"):
            with self.subTest(origin=origin):
                response = await self.start(origin)
                self.assertEqual(response.status_code, 403)

        with database.connect_db() as connection:
            count = connection.execute(
                "SELECT COUNT(*) FROM oauth_flows"
            ).fetchone()[0]
        self.assertEqual(count, 0)

    async def test_https_callback_uses_secure_cookie(self):
        self.client.base_url = "https://studio.example"
        self.settings_loader.return_value = replace(
            self.settings,
            redirect_uri="https://studio.example/oauth/mastodon/callback",
        )

        response = await self.start("https://studio.example")

        self.assertEqual(response.status_code, 303)
        self.assertIn(
            "secure",
            response.headers["set-cookie"].lower(),
        )

    async def test_configuration_error_has_safe_response(self):
        self.settings_loader.side_effect = ConfigurationError(
            "private configuration details"
        )

        response = await self.start()

        self.assertEqual(response.status_code, 503)
        self.assertNotIn("private configuration details", response.text)

    async def test_database_error_has_safe_response(self):
        with patch(
            "app.services.oauth.save_oauth_flow",
            side_effect=sqlite3.OperationalError("private database details"),
        ):
            response = await self.start()

        self.assertEqual(response.status_code, 503)
        self.assertNotIn("private database details", response.text)
        self.assertNotIn("set-cookie", response.headers)

    async def _callback_state(self):
        response = await self.start()
        return parse_qs(
            urlsplit(response.headers["location"]).query
        )["state"][0]

    def _provider_success(self, request):
        if request.url.path == "/oauth/token":
            return httpx.Response(200, json={
                "access_token": "dummy-access-token",
                "token_type": "Bearer",
                "scope": "read:accounts read:statuses write:statuses",
            })

        return httpx.Response(200, json={
            "id": "123",
            "acct": "demo-user",
        })

    def _mock_exchange(self, handler):
        return patch(
            "app.routes.oauth.complete_oauth",
            side_effect=lambda *args, **kwargs: complete_service(
                *args,
                **kwargs,
                transport=httpx.MockTransport(handler),
            ),
        )

    async def test_callback_saves_account_clears_cookie_and_blocks_replay(self):
        state = await self._callback_state()
        calls = []

        def provider(request):
            calls.append(request)
            return self._provider_success(request)

        with self._mock_exchange(provider):
            response = await self.client.get(
                "/oauth/mastodon/callback",
                params={"state": state, "code": "dummy-code"},
            )
            replay = await self.client.get(
                "/oauth/mastodon/callback",
                params={"state": state, "code": "dummy-code"},
            )

        self.assertEqual(response.status_code, 303)
        self.assertEqual(
            response.headers["location"],
            "/dashboard?mastodon=connected",
        )
        self.assertIn("Max-Age=0", response.headers["set-cookie"])
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertEqual(response.headers["referrer-policy"], "no-referrer")
        self.assertIsNone(self.client.cookies.get(OAUTH_COOKIE))
        self.assertEqual(len(list_accounts()), 1)
        self.assertNotIn("dummy-access-token", response.text)
        self.assertEqual(replay.status_code, 400)
        self.assertEqual(len(calls), 2)

    async def test_callback_rejects_wrong_state_and_missing_cookie(self):
        state = await self._callback_state()
        calls = []

        def provider(request):
            calls.append(request)
            return self._provider_success(request)

        with self._mock_exchange(provider):
            wrong = await self.client.get(
                "/oauth/mastodon/callback",
                params={"state": "x" * 43, "code": "dummy-code"},
            )
            self.client.cookies.clear()
            missing_cookie = await self.client.get(
                "/oauth/mastodon/callback",
                params={"state": state, "code": "dummy-code"},
            )

        self.assertEqual(wrong.status_code, 400)
        self.assertEqual(missing_cookie.status_code, 400)
        self.assertEqual(calls, [])
        self.assertEqual(list_accounts(), [])

    async def test_callback_denial_consumes_flow_and_hides_provider_error(self):
        state = await self._callback_state()

        response = await self.client.get(
            "/oauth/mastodon/callback",
            params={"state": state, "error": "private-provider-description"},
        )

        self.assertEqual(response.status_code, 400)
        self.assertNotIn("private-provider-description", response.text)
        self.assertIn("Max-Age=0", response.headers["set-cookie"])

        with database.connect_db() as connection:
            count = connection.execute(
                "SELECT COUNT(*) FROM oauth_flows"
            ).fetchone()[0]
        self.assertEqual(count, 0)

    async def test_callback_rejects_duplicate_parameters(self):
        state = await self._callback_state()

        with patch("app.routes.oauth.complete_oauth") as complete:
            response = await self.client.get(
                "/oauth/mastodon/callback",
                params=[
                    ("state", state),
                    ("state", "another-state"),
                    ("code", "dummy-code"),
                ],
            )

        self.assertEqual(response.status_code, 400)
        complete.assert_not_called()

    async def test_callback_network_error_is_safe_and_clears_cookie(self):
        state = await self._callback_state()

        def disconnect(request):
            raise httpx.ConnectError(
                "private-network-details",
                request=request,
            )

        with self._mock_exchange(disconnect):
            response = await self.client.get(
                "/oauth/mastodon/callback",
                params={"state": state, "code": "dummy-code"},
            )

        self.assertEqual(response.status_code, 502)
        self.assertNotIn("private-network-details", response.text)
        self.assertIn("Max-Age=0", response.headers["set-cookie"])
        self.assertEqual(list_accounts(), [])

    async def test_callback_database_error_is_safe(self):
        state = await self._callback_state()

        with self._mock_exchange(self._provider_success):
            with patch(
                "app.services.oauth.save_account",
                side_effect=sqlite3.OperationalError("private-database-details"),
            ):
                response = await self.client.get(
                    "/oauth/mastodon/callback",
                    params={"state": state, "code": "dummy-code"},
                )

        self.assertEqual(response.status_code, 503)
        self.assertNotIn("private-database-details", response.text)
        self.assertIn("Max-Age=0", response.headers["set-cookie"])

    async def test_callback_configuration_error_is_safe(self):
        self.settings_loader.side_effect = ConfigurationError(
            "private-client-secret"
        )

        response = await self.client.get(
            "/oauth/mastodon/callback",
            params={"state": "x" * 43, "code": "dummy-code"},
        )

        self.assertEqual(response.status_code, 503)
        self.assertNotIn("private-client-secret", response.text)
        self.assertEqual(response.headers["cache-control"], "no-store")

    async def test_callback_cannot_reconnect_during_revocation(self):
        account = save_account(
            self.settings.base_url,
            "123",
            "demo-user",
            "old-token",
            cipher=self.cipher,
        )

        with database.connect_db() as connection:
            with connection:
                connection.execute(
                    """
                    UPDATE connected_accounts
                    SET connection_status = 'revocation_pending'
                    WHERE id = ?
                    """,
                    (account["id"],),
                )

        state = await self._callback_state()

        with self._mock_exchange(self._provider_success):
            response = await self.client.get(
                "/oauth/mastodon/callback",
                params={"state": state, "code": "dummy-code"},
            )

        self.assertEqual(response.status_code, 409)
        self.assertIn("Max-Age=0", response.headers["set-cookie"])
        self.assertEqual(
            list_accounts()[0]["connection_status"],
            "revocation_pending",
        )

    async def test_accounts_endpoint_exposes_only_public_metadata(self):
        account = save_account(
            self.settings.base_url,
            "123",
            "demo-user",
            "private-test-token",
            cipher=self.cipher,
        )

        response = await self.client.get("/accounts")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), [{
            **account,
            "revocation_attempts": 0,
            "revocation_next_attempt_at": None,
            "revocation_paused": False,
        }])
        self.assertEqual(
            set(response.json()[0]),
            {
                "id",
                "platform",
                "server_url",
                "provider_account_id",
                "username",
                "connected_at",
                "connection_status",
                "revocation_attempts",
                "revocation_next_attempt_at",
                "revocation_paused",
            },
        )
        self.assertNotIn("private-test-token", response.text)

    async def test_accounts_endpoint_pagination_and_validation(self):
        accounts = [
            save_account(
                self.settings.base_url,
                provider_id,
                "demo-user",
                "dummy-token",
                cipher=self.cipher,
            )
            for provider_id in ("123", "456")
        ]

        response = await self.client.get("/accounts?limit=1")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()[0]["id"], accounts[1]["id"])

        response = await self.client.get("/accounts?limit=1&offset=1")
        self.assertEqual(response.json()[0]["id"], accounts[0]["id"])

        for query in ("limit=0", "limit=101", "offset=-1"):
            response = await self.client.get(f"/accounts?{query}")
            self.assertEqual(response.status_code, 422)
