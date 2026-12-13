import os
import unittest
import base64
from unittest.mock import patch

from app.config import load_mastodon_settings
from app.publishers.mastodon import MastodonPublisher
from app.publishers.registry import get_publisher
from app.config import load_mastodon_settings, resolve_publisher, load_token_cipher
from app.publishers.errors import ConfigurationError
from app.security.token_cipher import TokenCipher

class ConfigTests(unittest.TestCase):
    def setUp(self):
        environment = patch.dict(os.environ, {}, clear=True)
        environment.start()
        self.addCleanup(environment.stop)

        file_values = patch(
            "app.config.dotenv_values",
            return_value={},
        )
        self.file_values = file_values.start()
        self.addCleanup(file_values.stop)

    def test_registry_builds_mastodon_publisher(self):
        os.environ["MASTODON_BASE_URL"] = "https://mastodon.example/"
        os.environ["MASTODON_ACCESS_TOKEN"] = "test-token"

        publisher = get_publisher("mastodon")

        self.assertIsInstance(publisher, MastodonPublisher)
        self.assertEqual(
            publisher.base_url,
            "https://mastodon.example",
        )
        self.assertFalse(hasattr(publisher,"access_token"))

        settings = load_mastodon_settings()
        self.assertNotIn("test-token", repr(settings))

    def test_environment_overrides_file_values(self):
        self.file_values.return_value = {
            "MASTODON_BASE_URL": "https://file.example",
            "MASTODON_ACCESS_TOKEN": "file-token",
        }
        os.environ["MASTODON_BASE_URL"] = "https://environment.example"
        os.environ["MASTODON_ACCESS_TOKEN"] = "environment-token"

        settings = load_mastodon_settings()

        self.assertEqual(
            settings.base_url,
            "https://environment.example",
        )
        self.assertEqual(settings.access_token, "environment-token")

    def test_missing_token_has_clear_error(self):
        os.environ["MASTODON_BASE_URL"] = "https://mastodon.example"

        with self.assertRaisesRegex(
            ValueError,
            "MASTODON_BASE_URL and MASTODON_ACCESS_TOKEN are required.",
        ):
            load_mastodon_settings()

    def test_publisher_defaults_match_platforms(self):
        for platform in ("mock_x", "mock_linkedin", "mastodon"):
            with self.subTest(platform=platform):
                self.assertEqual(resolve_publisher(platform), platform)


    def test_publisher_override_uses_environment_precedence(self):
        self.file_values.return_value = {
            "PUBLISHER_MASTODON": "mock_linkedin",
        }
        os.environ["PUBLISHER_MASTODON"] = "mock_x"

        self.assertEqual(resolve_publisher("mastodon"), "mock_x")


    def test_unknown_publisher_override_is_rejected(self):
        os.environ["PUBLISHER_MASTODON"] = "unknown"

        with self.assertRaisesRegex(
            ValueError,
            "PUBLISHER_MASTODON must be",
        ):
            resolve_publisher("mastodon")

    def test_missing_encryption_key_has_clear_error(self):
        with self.assertRaisesRegex(
            ConfigurationError,
            "STUDIO_TOKEN_ENCRYPTION_KEY is required",
        ):
            load_token_cipher()

    def test_invalid_encryption_keys_are_rejected(self):
        short_key = base64.urlsafe_b64encode(bytes(16)).decode("ascii")

        for value in ("%%%", "replace-me", short_key, "é"):
            with self.subTest(value=value):
                os.environ["STUDIO_TOKEN_ENCRYPTION_KEY"] = value

                with self.assertRaisesRegex(
                    ConfigurationError,
                    "must be URL-safe Base64",
                ):
                    load_token_cipher()

    def test_encryption_key_can_load_from_file(self):
        key = bytes(range(32))
        self.file_values.return_value = {
            "STUDIO_TOKEN_ENCRYPTION_KEY":
                base64.urlsafe_b64encode(key).decode("ascii"),
        }

        cipher = load_token_cipher()
        encrypted = cipher.encrypt("dummy-token", "account-one")

        self.assertEqual(
            TokenCipher(key).decrypt(encrypted, "account-one"),
            "dummy-token",
        )

    def test_encryption_key_environment_overrides_file(self):
        file_key = bytes(range(32))
        environment_key = bytes(reversed(range(32)))

        self.file_values.return_value = {
            "STUDIO_TOKEN_ENCRYPTION_KEY":
                base64.urlsafe_b64encode(file_key).decode("ascii"),
        }
        os.environ["STUDIO_TOKEN_ENCRYPTION_KEY"] = (
            base64.urlsafe_b64encode(environment_key).decode("ascii")
        )

        encrypted = load_token_cipher().encrypt("dummy-token", "account-one")

        self.assertEqual(
            TokenCipher(environment_key).decrypt(encrypted, "account-one"),
            "dummy-token",
        )

        with self.assertRaises(ValueError):
            TokenCipher(file_key).decrypt(encrypted, "account-one")