import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import parse_qs

import httpx
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app import database
from app.config import MastodonOAuthSettings
from app.publishers.errors import ConfigurationError
from app.repositories.accounts import (
    AccountLifecycleConflict,
    begin_account_revocation,
    find_account,
    finish_account_revocation,
    load_account_token,
    save_account,
)
from app.security.token_cipher import TokenCipher
from app.services.account_revocation import (
    AccountRevocationError,
    revoke_connected_account,
)
from app.repositories.revocation_retries import resume_account_revocation


class AccountRevocationServiceTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)

        original = database.DB_PATH
        self.addCleanup(setattr, database, "DB_PATH", original)
        database.DB_PATH = Path(directory.name) / "revocation.db"
        database.init_db()

        self.cipher = TokenCipher(AESGCM.generate_key(bit_length=256))
        self.account = self.save()
        self.requests = []

        self.settings = MastodonOAuthSettings(
            base_url="https://example.social",
            client_id="test-client",
            client_secret="dummy-client-secret",
            redirect_uri="http://127.0.0.1:8002/oauth/mastodon/callback",
        )

        settings_patch = patch(
            "app.services.account_revocation.load_mastodon_oauth_settings",
            return_value=self.settings,
        )
        self.settings_loader = settings_patch.start()
        self.addCleanup(settings_patch.stop)

        cipher_patch = patch(
            "app.services.account_revocation.load_token_cipher",
            return_value=self.cipher,
        )
        self.cipher_loader = cipher_patch.start()
        self.addCleanup(cipher_patch.stop)

    def save(self, token="dummy-access-token"):
        return save_account(
            "https://example.social",
            "123",
            "demo-user",
            token,
            cipher=self.cipher,
        )

    def accept(self, request):
        self.requests.append(request)
        self.assertEqual(request.method, "POST")
        self.assertEqual(request.url.host, "example.social")
        self.assertEqual(request.url.path, "/oauth/revoke")

        form = parse_qs(request.content.decode())
        self.assertEqual(form["client_id"], ["test-client"])
        self.assertEqual(form["client_secret"], ["dummy-client-secret"])
        self.assertEqual(form["token"], ["dummy-access-token"])
        self.assertEqual(
            find_account(self.account["id"])["connection_status"],
            "revocation_pending",
        )
        return httpx.Response(200)

    def revoke(self, handler=None):
        return revoke_connected_account(
            self.account["id"],
            transport=httpx.MockTransport(handler or self.accept),
        )

    def stored_token(self):
        with database.connect_db() as connection:
            return connection.execute(
                "SELECT encrypted_token FROM connected_accounts WHERE id = ?",
                (self.account["id"],),
            ).fetchone()[0]

    def allow_retry(self):
        with database.connect_db() as connection:
            paused = connection.execute(
                "SELECT paused FROM account_revocation_retries WHERE account_id = ?", (self.account["id"],),
            ).fetchone()
        if paused and paused[0]:
            resume_account_revocation(self.account["id"])
        with database.connect_db() as connection:
            with connection:
                connection.execute(
                    "UPDATE account_revocation_retries SET next_attempt_at = ?, provider_not_before = ? WHERE account_id = ?",
                    ((datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(),
                     (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(), self.account["id"]),
                )

    def test_success_clears_token_and_repeat_needs_no_credentials(self):
        result = self.revoke()

        self.assertEqual(result["connection_status"], "revoked")
        self.assertEqual(self.stored_token(), "")
        self.assertNotIn("dummy-access-token", str(result))

        self.settings_loader.side_effect = ConfigurationError("Unavailable")
        self.assertEqual(self.revoke(), result)
        self.assertEqual(len(self.requests), 1)

    def test_provider_failures_preserve_retry_token_and_hide_body(self):
        original = self.stored_token()

        for status in (302, 403, 429, 500):
            with self.subTest(status=status):
                self.allow_retry()
                def reject(request):
                    self.requests.append(request)
                    self.assertEqual(request.url.host, "example.social")
                    return httpx.Response(
                        status,
                        text="private-provider-body",
                        headers={"Location": "https://other.example/revoke"},
                    )

                with self.assertRaises(AccountRevocationError) as caught:
                    self.revoke(reject)

                self.assertNotIn("private-provider-body", str(caught.exception))
                self.assertEqual(self.stored_token(), original)
                self.assertEqual(
                    find_account(self.account["id"])["connection_status"],
                    "revocation_pending",
                )

        self.assertEqual(len(self.requests), 4)

    def test_timeout_can_retry_with_preserved_credentials(self):
        original = self.stored_token()

        def disconnect(request):
            raise httpx.ReadTimeout("private-network-details", request=request)

        with self.assertRaises(AccountRevocationError) as caught:
            self.revoke(disconnect)

        self.assertEqual(caught.exception.status_code, 504)
        self.assertNotIn("private-network-details", str(caught.exception))
        self.assertEqual(self.stored_token(), original)
        self.allow_retry()
        self.assertEqual(self.revoke()["connection_status"], "revoked")

    def test_missing_configuration_or_wrong_key_keeps_account_disabled(self):
        with patch(
            "app.services.account_revocation.load_mastodon_oauth_settings",
            side_effect=ConfigurationError("private-config-details"),
        ):
            with self.assertRaises(AccountRevocationError) as caught:
                self.revoke()

        self.assertEqual(caught.exception.status_code, 503)
        self.assertNotIn("private-config-details", str(caught.exception))

        self.cipher_loader.return_value = TokenCipher(
            AESGCM.generate_key(bit_length=256)
        )
        self.allow_retry()

        with self.assertRaises(AccountRevocationError):
            self.revoke()

        self.assertEqual(self.requests, [])
        self.assertTrue(self.stored_token())
        self.assertEqual(
            find_account(self.account["id"])["connection_status"],
            "revocation_pending",
        )

    def test_server_mismatch_prevents_credential_transmission(self):
        self.settings_loader.return_value = replace(
            self.settings,
            base_url="https://other.social",
        )

        with self.assertRaises(AccountRevocationError):
            self.revoke()

        self.assertEqual(self.requests, [])
        self.assertEqual(
            find_account(self.account["id"])["connection_status"],
            "revocation_pending",
        )

    def test_reconnection_is_blocked_during_provider_request(self):
        def provider(request):
            with self.assertRaises(AccountLifecycleConflict):
                self.save(token="replacement-token")
            return self.accept(request)

        self.assertEqual(
            self.revoke(provider)["connection_status"],
            "revoked",
        )

    def test_stale_completion_preserves_reconnected_credentials(self):
        def provider(request):
            with database.connect_db() as connection:
                with connection:
                    connection.execute(
                        "UPDATE account_revocation_retries SET lease_expires_at = ?",
                        ((datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(),),
                    )
            other = begin_account_revocation(self.account["id"])
            finish_account_revocation(other)
            self.save(token="replacement-token")
            return httpx.Response(200)

        with self.assertRaises(AccountLifecycleConflict):
            self.revoke(provider)

        self.assertEqual(
            load_account_token(self.account["id"], cipher=self.cipher),
            "replacement-token",
        )
        self.assertEqual(
            find_account(self.account["id"])["connection_status"],
            "active",
        )

    def test_missing_account_does_not_contact_provider(self):
        with self.assertRaises(LookupError):
            revoke_connected_account(
                999,
                transport=httpx.MockTransport(self.accept),
            )

        self.assertEqual(self.requests, [])
        self.settings_loader.assert_not_called()
