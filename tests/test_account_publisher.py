import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app import database
from app.publishers.errors import ConfigurationError
from app.publishers.registry import get_publisher
from app.repositories.accounts import save_account
from app.security.token_cipher import TokenCipher


class AccountPublisherTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)

        original = database.DB_PATH
        self.addCleanup(setattr, database, "DB_PATH", original)
        database.DB_PATH = Path(directory.name) / "account-publisher.db"
        database.init_db()

        self.cipher = TokenCipher(AESGCM.generate_key(bit_length=256))
        self.account = self.save("account-token")

        cipher_patch = patch(
            "app.publishers.registry.load_token_cipher",
            return_value=self.cipher,
        )
        cipher_patch.start()
        self.addCleanup(cipher_patch.stop)

    def save(self, token):
        return save_account(
            "https://account.example",
            "123",
            "demo-user",
            token,
            cipher=self.cipher,
        )

    def assert_publishes_with(self, token):
        publisher = get_publisher(
            "mastodon",
            account_id=self.account["id"],
        )

        def accept(request):
            self.assertEqual(request.url.host, "account.example")
            self.assertEqual(
                request.headers["Authorization"],
                f"Bearer {token}",
            )
            return httpx.Response(200, json={
                "id": "post-123",
                "url": "https://account.example/@demo-user/post-123",
            })

        publisher.transport = httpx.MockTransport(accept)
        result = publisher.publish("Dummy publication.", "account-test-key")
        self.assertEqual(result.post_id, "post-123")

    def test_selected_account_does_not_use_static_credentials(self):
        with patch(
            "app.publishers.registry.load_mastodon_settings",
            side_effect=AssertionError("Static credentials were accessed."),
        ):
            self.assert_publishes_with("account-token")

    def test_reconnected_account_uses_updated_token(self):
        updated = self.save("replacement-token")

        self.assertEqual(updated["id"], self.account["id"])
        self.assert_publishes_with("replacement-token")

    def test_missing_account_is_configuration_error(self):
        with self.assertRaises(ConfigurationError):
            get_publisher("mastodon", account_id=999)

    def test_wrong_encryption_key_has_safe_configuration_error(self):
        wrong_cipher = TokenCipher(AESGCM.generate_key(bit_length=256))

        with patch(
            "app.publishers.registry.load_token_cipher",
            return_value=wrong_cipher,
        ):
            with self.assertRaises(ConfigurationError) as caught:
                get_publisher(
                    "mastodon",
                    account_id=self.account["id"],
                )

        self.assertNotIn("account-token", str(caught.exception))

    def test_connected_account_cannot_be_used_with_mock_adapter(self):
        for adapter in ("mock_x", "mock_linkedin"):
            with self.subTest(adapter=adapter):
                with self.assertRaises(ConfigurationError):
                    get_publisher(
                        adapter,
                        account_id=self.account["id"],
                    )