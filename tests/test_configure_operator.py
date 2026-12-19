import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from dotenv import dotenv_values

from scripts import configure_operator

PASSWORD = "dummy-operator-password-for-setup-tests"


class ConfigureOperatorTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / ".env"
        replacement = patch.object(configure_operator, "ENV_PATH", self.path)
        replacement.start()
        self.addCleanup(replacement.stop)

    def test_saves_credentials_preserves_other_settings_and_does_not_print_password(self):
        self.path.write_text("GEMINI_API_KEY=dummy-existing-value\n", encoding="utf-8")
        with patch("builtins.input", return_value="admin"), patch("scripts.configure_operator.getpass", side_effect=[PASSWORD, PASSWORD]), patch("builtins.print") as output:
            configure_operator.main()
        values = dotenv_values(self.path)
        self.assertEqual(values["STUDIO_OPERATOR_PASSWORD"], PASSWORD)
        self.assertEqual(values["STUDIO_OPERATOR_USERNAME"], "admin")
        self.assertEqual(values["GEMINI_API_KEY"], "dummy-existing-value")
        self.assertNotIn(PASSWORD, str(output.call_args_list))

    def test_mismatch_does_not_write_settings(self):
        with patch("builtins.input", return_value="admin"), patch("scripts.configure_operator.getpass", side_effect=[PASSWORD, "different"]):
            with self.assertRaises(SystemExit):
                configure_operator.main()
        self.assertFalse(self.path.exists())

    def test_weak_password_does_not_write_settings(self):
        with patch("builtins.input", return_value="admin"), patch("scripts.configure_operator.getpass", side_effect=["short", "short"]):
            with self.assertRaises(SystemExit):
                configure_operator.main()
        self.assertFalse(self.path.exists())
