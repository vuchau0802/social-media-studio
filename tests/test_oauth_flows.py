import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest.mock import patch

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app import database
from app.config import MastodonOAuthSettings
from app.repositories.oauth_flows import (
    OAuthStateError,
    consume_oauth_flow,
    save_oauth_flow,
)
from app.security.oauth import create_oauth_secrets
from app.security.token_cipher import TokenCipher


class OAuthFlowTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)

        original = database.DB_PATH
        self.addCleanup(setattr, database, "DB_PATH", original)
        database.DB_PATH = Path(directory.name) / "oauth.db"
        database.init_db()

        self.cipher = TokenCipher(AESGCM.generate_key(bit_length=256))
        self.settings = MastodonOAuthSettings(
            base_url="https://example.social",
            client_id="test-client",
            client_secret="dummy-secret",
            redirect_uri="http://127.0.0.1:8002/oauth/mastodon/callback",
        )
        self.flow = create_oauth_secrets()

    def save(self):
        save_oauth_flow(
            self.flow, self.settings, cipher=self.cipher,
        )

    def consume(self):
        return consume_oauth_flow(
            self.flow.state,
            self.flow.browser_binding,
            self.settings,
            cipher=self.cipher,
        )

    def test_flow_can_only_be_consumed_once(self):
        self.save()
        self.assertEqual(self.consume(), self.flow.code_verifier)

        with self.assertRaises(OAuthStateError):
            self.consume()

    def test_wrong_state_or_browser_preserves_valid_flow(self):
        self.save()
        other = create_oauth_secrets()

        for state, browser in (
            (other.state, self.flow.browser_binding),
            (self.flow.state, other.browser_binding),
        ):
            with self.assertRaises(OAuthStateError):
                consume_oauth_flow(
                    state, browser, self.settings, cipher=self.cipher,
                )

        self.assertEqual(self.consume(), self.flow.code_verifier)

    def test_flow_expires_after_ten_minutes(self):
        with patch("app.repositories.oauth_flows.time.time", return_value=1000):
            self.save()

        with patch("app.repositories.oauth_flows.time.time", return_value=1600):
            with self.assertRaises(OAuthStateError):
                self.consume()

    def test_changed_configuration_is_rejected(self):
        self.save()

        for changed in (
            replace(self.settings, client_id="different-client"),
            replace(self.settings, base_url="https://other.social"),
            replace(
                self.settings,
                redirect_uri="https://studio.example/oauth/mastodon/callback",
            ),
        ):
            with self.assertRaises(OAuthStateError):
                consume_oauth_flow(
                    self.flow.state,
                    self.flow.browser_binding,
                    changed,
                    cipher=self.cipher,
                )

        self.assertEqual(self.consume(), self.flow.code_verifier)

    def test_database_does_not_store_raw_flow_secrets(self):
        self.save()

        with database.connect_db() as connection:
            row = connection.execute(
                "SELECT * FROM oauth_flows"
            ).fetchone()

        for secret in (
            self.flow.state,
            self.flow.browser_binding,
            self.flow.code_verifier,
            self.settings.client_secret,
        ):
            self.assertNotIn(secret, repr(row))

    def test_decryption_failure_rolls_back_consumption(self):
        self.save()
        other = TokenCipher(AESGCM.generate_key(bit_length=256))

        with self.assertRaises(OAuthStateError):
            consume_oauth_flow(
                self.flow.state,
                self.flow.browser_binding,
                self.settings,
                cipher=other,
            )

        self.assertEqual(self.consume(), self.flow.code_verifier)

    def test_concurrent_callbacks_have_only_one_winner(self):
        self.save()
        barrier = Barrier(2)

        def attempt():
            barrier.wait(timeout=5)
            try:
                self.consume()
                return "accepted"
            except OAuthStateError:
                return "rejected"

        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(attempt) for _ in range(2)]
            outcomes = [future.result(timeout=10) for future in futures]

        self.assertCountEqual(outcomes, ["accepted", "rejected"])