import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import parse_qs

import httpx
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app import database
from app.config import MastodonOAuthSettings
from app.repositories.accounts import list_accounts, load_account_token
from app.repositories.oauth_flows import (
    OAuthStateError,
    save_oauth_flow,
)
from app.security.oauth import create_oauth_secrets
from app.security.token_cipher import TokenCipher
from app.services.oauth import OAuthConnectionError, complete_oauth


class OAuthCallbackServiceTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)

        original = database.DB_PATH
        self.addCleanup(setattr, database, "DB_PATH", original)
        database.DB_PATH = Path(directory.name) / "callback.db"
        database.init_db()

        self.settings = MastodonOAuthSettings(
            base_url="https://example.social",
            client_id="test-client",
            client_secret="dummy-secret",
            redirect_uri="http://127.0.0.1:8002/oauth/mastodon/callback",
        )
        self.cipher = TokenCipher(AESGCM.generate_key(bit_length=256))
        self.requests = []
        self.token_payload = {
            "access_token": "dummy-access-token",
            "token_type": "Bearer",
            "scope": "read:accounts read:statuses write:statuses",
        }
        self.account_payload = {"id": "123", "acct": "demo-user"}
        self.flow = self.new_flow()

    def new_flow(self):
        flow = create_oauth_secrets()
        save_oauth_flow(flow, self.settings, cipher=self.cipher)
        return flow

    def handler(self, request):
        self.requests.append(request)

        if request.url.path == "/oauth/token":
            return httpx.Response(200, json=self.token_payload)

        if request.url.path == "/api/v1/accounts/verify_credentials":
            self.assertEqual(
                request.headers["Authorization"],
                "Bearer dummy-access-token",
            )
            return httpx.Response(200, json=self.account_payload)

        raise AssertionError("Unexpected provider request.")

    def finish(self, flow=None, handler=None, provider_error=None):
        flow = flow or self.flow
        return complete_oauth(
            flow.state,
            flow.browser_binding,
            "dummy-code",
            self.settings,
            cipher=self.cipher,
            provider_error=provider_error,
            transport=httpx.MockTransport(handler or self.handler),
        )

    def test_success_exchanges_code_and_saves_encrypted_token(self):
        account = self.finish()

        form = parse_qs(self.requests[0].content.decode())
        self.assertEqual(form["code"], ["dummy-code"])
        self.assertEqual(form["code_verifier"], [self.flow.code_verifier])
        self.assertEqual(form["client_secret"], ["dummy-secret"])
        self.assertEqual(form["redirect_uri"], [self.settings.redirect_uri])

        self.assertEqual(account["provider_account_id"], "123")
        self.assertNotIn("encrypted_token", account)
        self.assertNotIn("dummy-access-token", str(account))
        self.assertEqual(
            load_account_token(account["id"], cipher=self.cipher),
            "dummy-access-token",
        )

    def test_callback_replay_does_not_contact_provider_again(self):
        self.finish()
        count = len(self.requests)

        with self.assertRaises(OAuthStateError):
            self.finish()

        self.assertEqual(len(self.requests), count)

    def test_wrong_browser_does_not_contact_provider(self):
        other = create_oauth_secrets()

        with self.assertRaises(OAuthStateError):
            complete_oauth(
                self.flow.state,
                other.browser_binding,
                "dummy-code",
                self.settings,
                cipher=self.cipher,
                transport=httpx.MockTransport(self.handler),
            )

        self.assertEqual(self.requests, [])
        self.assertEqual(list_accounts(), [])

    def test_denied_authorization_consumes_flow_without_provider_call(self):
        with self.assertRaises(OAuthConnectionError):
            self.finish(provider_error="access_denied")

        self.assertEqual(self.requests, [])

        with self.assertRaises(OAuthStateError):
            self.finish()

    def test_provider_failures_do_not_save_account_or_expose_body(self):
        for path in (
            "/oauth/token",
            "/api/v1/accounts/verify_credentials",
        ):
            with self.subTest(path=path):
                flow = self.new_flow()

                def reject(request):
                    if request.url.path == path:
                        return httpx.Response(
                            403,
                            text="private-provider-message",
                        )
                    return self.handler(request)

                with self.assertRaises(OAuthConnectionError) as caught:
                    self.finish(flow=flow, handler=reject)

                self.assertNotIn("private-provider-message", str(caught.exception))
                self.assertEqual(list_accounts(), [])

    def test_missing_status_read_permission_is_rejected(self):
        self.token_payload["scope"] = "read:accounts write:statuses"
        with self.assertRaisesRegex(OAuthConnectionError, "Required permissions"):
            self.finish(flow=self.flow)
        self.assertEqual(list_accounts(), [])

    def test_invalid_token_or_account_payload_is_rejected(self):
        cases = (
            ({}, {"id": "123", "acct": "demo-user"}),
            (
                {
                    "access_token": "dummy-access-token",
                    "token_type": "Bearer",
                    "scope": "read:accounts",
                },
                {"id": "123", "acct": "demo-user"},
            ),
            (
                {
                    "access_token": "dummy-access-token",
                    "token_type": "Bearer",
                    "scope": "read:accounts read:statuses write:statuses",
                },
                {},
            ),
        )

        for token_payload, account_payload in cases:
            with self.subTest(token_payload=token_payload):
                self.token_payload = token_payload
                self.account_payload = account_payload

                with self.assertRaises(OAuthConnectionError):
                    self.finish(flow=self.new_flow())

                self.assertEqual(list_accounts(), [])

    def test_network_failure_has_safe_error(self):
        def disconnect(request):
            raise httpx.ConnectError(
                "private-network-details",
                request=request,
            )

        with self.assertRaises(OAuthConnectionError) as caught:
            self.finish(handler=disconnect)

        self.assertNotIn("private-network-details", str(caught.exception))
        self.assertEqual(list_accounts(), [])
