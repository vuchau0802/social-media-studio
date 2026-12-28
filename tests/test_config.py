import os
import unittest
import base64
from unittest.mock import patch

from app.config import load_mastodon_settings
from app.publishers.mastodon import MastodonPublisher
from app.publishers.registry import get_publisher
from app.config import load_mastodon_settings, resolve_publisher, load_token_cipher, load_mastodon_oauth_settings
from app.publishers.errors import ConfigurationError
from app.security.token_cipher import TokenCipher

class ConfigTests(unittest.TestCase):
    def test_static_and_oauth_reject_the_same_invalid_server_origins(self):
        os.environ.update({
            "MASTODON_ACCESS_TOKEN": "dummy-token", "MASTODON_CLIENT_ID": "dummy-client",
            "MASTODON_CLIENT_SECRET": "dummy-secret",
            "MASTODON_REDIRECT_URI": "http://127.0.0.1:8002/oauth/mastodon/callback",
        })
        for origin in (
            "https://example.social:0", "https://example.social:65536",
            "https://example.social:bad", "https://exam ple.social",
            "https://example.social\\evil", "https://[invalid",
            "https://exam\tple.social", "https://exam\nple.social",
        ):
            with self.subTest(origin=origin):
                os.environ["MASTODON_BASE_URL"] = origin
                for loader in (load_mastodon_settings, load_mastodon_oauth_settings):
                    with self.assertRaises(ConfigurationError):
                        loader()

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

    def _set_oauth_environment(self):
            os.environ.update({
            "MASTODON_BASE_URL": "https://example.social",
            "MASTODON_CLIENT_ID": "test-client",
            "MASTODON_CLIENT_SECRET": "dummy-client-secret",
            "MASTODON_REDIRECT_URI":
                "http://127.0.0.1:8002/oauth/mastodon/callback",
        })

    def test_oauth_loads_without_static_access_token(self):
        self._set_oauth_environment()

        settings = load_mastodon_oauth_settings()

        self.assertEqual(settings.base_url, "https://example.social")
        self.assertEqual(settings.client_id, "test-client")
        self.assertNotIn("dummy-client-secret", repr(settings))

    def test_oauth_requires_all_settings(self):
        self._set_oauth_environment()

        for name in (
            "MASTODON_BASE_URL",
            "MASTODON_CLIENT_ID",
            "MASTODON_CLIENT_SECRET",
            "MASTODON_REDIRECT_URI",
        ):
            with self.subTest(name=name):
                original = os.environ.pop(name)
                try:
                    with self.assertRaises(ConfigurationError):
                        load_mastodon_oauth_settings()
                finally:
                    os.environ[name] = original

    def test_oauth_environment_overrides_file(self):
        self.file_values.return_value = {
            "MASTODON_BASE_URL": "https://file.social",
            "MASTODON_CLIENT_ID": "file-client",
            "MASTODON_CLIENT_SECRET": "file-secret",
            "MASTODON_REDIRECT_URI":
                "https://file.example/oauth/mastodon/callback",
        }
        self._set_oauth_environment()

        settings = load_mastodon_oauth_settings()

        self.assertEqual(settings.base_url, "https://example.social")
        self.assertEqual(settings.client_secret, "dummy-client-secret")

    def test_oauth_rejects_invalid_server_origins(self):
        self._set_oauth_environment()

        for value in (
            "http://example.social",
            "https://example.social/path",
            "https://user:password@example.social",
            "https://example.social?query=1",
            "https://example.social:invalid",
        ):
            with self.subTest(value=value):
                os.environ["MASTODON_BASE_URL"] = value
                with self.assertRaises(ConfigurationError):
                    load_mastodon_oauth_settings()

    def test_oauth_rejects_unsafe_callbacks(self):
        self._set_oauth_environment()

        for value in (
            "http://external.example/oauth/mastodon/callback",
            "https://example.com/wrong-path",
            "http://127.0.0.1:8002/oauth/mastodon/callback?extra=1",
            "http://127.0.0.1:8002/oauth/mastodon/callback#fragment",
            "http://user:password@127.0.0.1:8002/oauth/mastodon/callback",
        ):
            with self.subTest(value=value):
                os.environ["MASTODON_REDIRECT_URI"] = value
                with self.assertRaises(ConfigurationError):
                    load_mastodon_oauth_settings()

    def test_oauth_accepts_https_callback(self):
        self._set_oauth_environment()
        os.environ["MASTODON_REDIRECT_URI"] = (
            "https://studio.example/oauth/mastodon/callback"
        )

        settings = load_mastodon_oauth_settings()

        self.assertEqual(
            settings.redirect_uri,
            "https://studio.example/oauth/mastodon/callback",
        )
