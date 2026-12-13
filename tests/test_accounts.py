import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app import database
from app.repositories.accounts import (
    list_accounts,
    load_account_token,
    save_account,
)
from app.security.token_cipher import TokenCipher


class AccountRepositoryTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)

        original_path = database.DB_PATH
        self.addCleanup(setattr, database, "DB_PATH", original_path)
        database.DB_PATH = Path(directory.name) / "accounts.db"
        database.init_db()

        self.cipher = TokenCipher(AESGCM.generate_key(bit_length=256))

    def save(self, provider_id="123", token="dummy-secret"):
        return save_account(
            "https://example.social",
            provider_id,
            "demo-user",
            token,
            cipher=self.cipher,
        )

    def test_token_is_encrypted_and_omitted_from_metadata(self):
        account = self.save()

        with database.connect_db() as connection:
            stored = connection.execute(
                "SELECT encrypted_token FROM connected_accounts"
            ).fetchone()[0]

        self.assertTrue(stored.startswith("v1."))
        self.assertNotIn("dummy-secret", stored)
        self.assertNotIn("encrypted_token", account)
        self.assertNotIn("dummy-secret", str(list_accounts()))
        self.assertEqual(
            load_account_token(account["id"], cipher=self.cipher),
            "dummy-secret",
        )

    def test_reconnecting_preserves_account_id_and_updates_token(self):
        first = self.save(token="old-token")
        second = self.save(token="new-token")

        self.assertEqual(first["id"], second["id"])
        self.assertEqual(len(list_accounts()), 1)
        self.assertEqual(
            load_account_token(first["id"], cipher=self.cipher),
            "new-token",
        )

    def test_ciphertext_cannot_move_between_accounts(self):
        first = self.save(provider_id="123")
        second = self.save(provider_id="456")

        with database.connect_db() as connection:
            with connection:
                connection.execute(
                    """
                    UPDATE connected_accounts
                    SET encrypted_token = (
                        SELECT encrypted_token FROM connected_accounts
                        WHERE id = ?
                    )
                    WHERE id = ?
                    """,
                    (first["id"], second["id"]),
                )

        with self.assertRaisesRegex(ValueError, "Unable to decrypt"):
            load_account_token(second["id"], cipher=self.cipher)

    def test_wrong_key_cannot_read_account_token(self):
        account = self.save()
        other = TokenCipher(AESGCM.generate_key(bit_length=256))

        with self.assertRaises(ValueError):
            load_account_token(account["id"], cipher=other)

    def test_account_listing_is_paginated(self):
        first = self.save(provider_id="123")
        second = self.save(provider_id="456")

        self.assertEqual(list_accounts(limit=1)[0]["id"], second["id"])
        self.assertEqual(
            list_accounts(limit=1, offset=1)[0]["id"],
            first["id"],
        )

        with self.assertRaises(ValueError):
            list_accounts(limit=101)

    def test_missing_account_has_clear_error(self):
        with self.assertRaisesRegex(LookupError, "not found"):
            load_account_token(999, cipher=self.cipher)