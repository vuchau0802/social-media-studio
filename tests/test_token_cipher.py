import base64
import unittest

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.security.token_cipher import TokenCipher


class TokenCipherTests(unittest.TestCase):
    def setUp(self):
        self.cipher = TokenCipher(AESGCM.generate_key(bit_length=256))
        self.context = "mastodon:https://example.social:account-123"
        self.token = "dummy-access-token"

    def test_round_trip(self):
        encrypted = self.cipher.encrypt(self.token, self.context)

        self.assertTrue(encrypted.startswith("v1."))
        self.assertNotIn(self.token, encrypted)
        self.assertEqual(
            self.cipher.decrypt(encrypted, self.context),
            self.token,
        )

    def test_repeated_encryption_uses_fresh_nonce(self):
        first = self.cipher.encrypt(self.token, self.context)
        second = self.cipher.encrypt(self.token, self.context)

        self.assertNotEqual(first, second)
        self.assertEqual(
            self.cipher.decrypt(second, self.context),
            self.token,
        )

    def test_wrong_key_rejected(self):
        encrypted = self.cipher.encrypt(self.token, self.context)
        other = TokenCipher(AESGCM.generate_key(bit_length=256))

        with self.assertRaisesRegex(ValueError, "Unable to decrypt"):
            other.decrypt(encrypted, self.context)

    def test_wrong_context_rejected(self):
        encrypted = self.cipher.encrypt(self.token, self.context)

        with self.assertRaisesRegex(ValueError, "Unable to decrypt"):
            self.cipher.decrypt(encrypted, "another-account")

    def test_tampering_rejected(self):
        encrypted = self.cipher.encrypt(self.token, self.context)
        payload = bytearray(base64.urlsafe_b64decode(encrypted[3:]))
        payload[-1] ^= 1
        tampered = "v1." + base64.urlsafe_b64encode(payload).decode("ascii")

        with self.assertRaisesRegex(ValueError, "Unable to decrypt"):
            self.cipher.decrypt(tampered, self.context)

    def test_malformed_envelopes_rejected(self):
        for value in ("", "v2.abc", "v1.%%%", "v1.YQ=="):
            with self.subTest(value=value):
                with self.assertRaisesRegex(ValueError, "Unable to decrypt"):
                    self.cipher.decrypt(value, self.context)

    def test_requires_32_byte_key(self):
        for length in (0, 16, 24, 31, 33):
            with self.subTest(length=length):
                with self.assertRaises(ValueError):
                    TokenCipher(bytes(length))

    def test_blank_token_or_context_rejected(self):
        for value in ("", "   "):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    self.cipher.encrypt(value, self.context)

                with self.assertRaises(ValueError):
                    self.cipher.encrypt(self.token, value)