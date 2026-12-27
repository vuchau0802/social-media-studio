import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app import database
from app.repositories.accounts import (
    AccountLifecycleConflict,
    begin_account_revocation,
    decrypt_revocation_token,
    find_account,
    finish_account_revocation,
    list_accounts,
    load_account_token,
    save_account,
)
from app.security.token_cipher import TokenCipher
from app.repositories.revocation_retries import RevocationRetryBlocked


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

    def set_status(self, account_id, status):
        with database.connect_db() as connection:
            with connection:
                connection.execute(
                    """
                    UPDATE connected_accounts
                    SET connection_status = ?
                    WHERE id = ?
                    """,
                    (status, account_id),
                )

    def test_inactive_accounts_cannot_supply_tokens(self):
        account = self.save()

        for status in ("revocation_pending", "revoked"):
            with self.subTest(status=status):
                self.set_status(account["id"], status)
                with self.assertRaises(LookupError):
                    load_account_token(account["id"], cipher=self.cipher)

    def test_revocation_pending_prevents_reconnection(self):
        account = self.save()

        with database.connect_db() as connection:
            original = connection.execute(
                "SELECT encrypted_token FROM connected_accounts WHERE id = ?",
                (account["id"],),
            ).fetchone()[0]

        self.set_status(account["id"], "revocation_pending")

        with self.assertRaises(AccountLifecycleConflict):
            self.save(token="replacement-token")

        with database.connect_db() as connection:
            current = connection.execute(
                "SELECT encrypted_token FROM connected_accounts WHERE id = ?",
                (account["id"],),
            ).fetchone()[0]

        self.assertEqual(current, original)

    def test_reconnection_after_revocation_preserves_account_id(self):
        account = self.save()
        self.set_status(account["id"], "revoked")

        reconnected = self.save(token="replacement-token")

        self.assertEqual(reconnected["id"], account["id"])
        self.assertEqual(reconnected["connection_status"], "active")
        self.assertEqual(
            load_account_token(account["id"], cipher=self.cipher),
            "replacement-token",
        )

    def test_begin_revocation_disables_account_and_preserves_retry_token(self):
        account = self.save()
        revocation = begin_account_revocation(account["id"])

        self.assertEqual(
            find_account(account["id"])["connection_status"],
            "revocation_pending",
        )
        self.assertEqual(
            decrypt_revocation_token(revocation, cipher=self.cipher),
            "dummy-secret",
        )
        self.assertNotIn(revocation.encrypted_token, repr(revocation))

        with self.assertRaises(LookupError):
            load_account_token(account["id"], cipher=self.cipher)

    def test_finish_revocation_clears_stored_token(self):
        account = self.save()
        revocation = begin_account_revocation(account["id"])

        result = finish_account_revocation(revocation)

        self.assertEqual(result["id"], account["id"])
        self.assertEqual(result["connection_status"], "revoked")
        self.assertNotIn("encrypted_token", result)

        with database.connect_db() as connection:
            stored = connection.execute(
                "SELECT encrypted_token FROM connected_accounts WHERE id = ?",
                (account["id"],),
            ).fetchone()[0]

        self.assertEqual(stored, "")

    def test_revocation_retries_and_completion_are_idempotent(self):
        account = self.save()
        first = begin_account_revocation(account["id"])
        with self.assertRaises(RevocationRetryBlocked):
            begin_account_revocation(account["id"])

        completed = finish_account_revocation(first)
        repeated = finish_account_revocation(first)

        self.assertEqual(completed, repeated)
        self.assertIsNone(begin_account_revocation(account["id"]))

    def test_late_completion_cannot_erase_reconnected_credentials(self):
        account = self.save()
        revocation = begin_account_revocation(account["id"])
        finish_account_revocation(revocation)

        reconnected = self.save(token="replacement-token")

        with self.assertRaises(AccountLifecycleConflict):
            finish_account_revocation(revocation)

        self.assertEqual(reconnected["id"], account["id"])
        self.assertEqual(
            load_account_token(account["id"], cipher=self.cipher),
            "replacement-token",
        )

    def test_missing_account_revocation_has_clear_error(self):
        with self.assertRaises(LookupError):
            begin_account_revocation(999)

        account = self.save()
        revocation = begin_account_revocation(account["id"])

        with database.connect_db() as connection:
            with connection:
                connection.execute(
                    "DELETE FROM connected_accounts WHERE id = ?",
                    (account["id"],),
                )

        with self.assertRaises(LookupError):
            finish_account_revocation(revocation)
