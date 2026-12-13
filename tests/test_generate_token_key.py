import base64
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from dotenv import dotenv_values

from scripts import generate_token_key as generator


class GenerateTokenKeyTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.env_path = Path(directory.name) / ".env"

        environment = patch.dict(os.environ, {}, clear=True)
        environment.start()
        self.addCleanup(environment.stop)

    def test_creates_file_with_valid_key(self):
        self.assertTrue(generator.generate_key(self.env_path))

        encoded = dotenv_values(self.env_path)[generator.KEY_NAME]
        self.assertEqual(len(base64.urlsafe_b64decode(encoded)), 32)

    def test_preserves_other_settings_and_fills_blank_key(self):
        self.env_path.write_text(
            "MASTODON_ACCESS_TOKEN=dummy-existing-token\n"
            "STUDIO_TOKEN_ENCRYPTION_KEY=\n",
            encoding="utf-8",
        )

        self.assertTrue(generator.generate_key(self.env_path))
        values = dotenv_values(self.env_path)

        self.assertEqual(
            values["MASTODON_ACCESS_TOKEN"],
            "dummy-existing-token",
        )
        self.assertTrue(values[generator.KEY_NAME])

    def test_existing_file_key_is_preserved(self):
        generator.generate_key(self.env_path)
        original = self.env_path.read_bytes()

        self.assertFalse(generator.generate_key(self.env_path))
        self.assertEqual(self.env_path.read_bytes(), original)

    def test_environment_key_prevents_file_write(self):
        os.environ[generator.KEY_NAME] = "existing-environment-value"

        self.assertFalse(generator.generate_key(self.env_path))
        self.assertFalse(self.env_path.exists())

    def test_command_does_not_print_key(self):
        with patch.object(generator, "ENV_PATH", self.env_path):
            with patch("builtins.print") as output:
                generator.main()

        encoded = dotenv_values(self.env_path)[generator.KEY_NAME]
        self.assertNotIn(encoded, str(output.call_args_list))