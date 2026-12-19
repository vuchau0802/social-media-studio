import os
import unittest
from unittest.mock import patch

from app.config import load_generation_max_ai_attempts
from app.publishers.errors import ConfigurationError


class AIAttemptConfigTests(unittest.TestCase):
    def test_default_limit_is_ten(self):
        with patch("app.config.dotenv_values", return_value={}):
            with patch.dict(os.environ, {}, clear=True):
                self.assertEqual(
                    load_generation_max_ai_attempts(),
                    10,
                )

    def test_environment_overrides_file(self):
        variable = "GENERATION_MAX_AI_ATTEMPTS_PER_ARTICLE"

        with patch(
            "app.config.dotenv_values",
            return_value={variable: "5"},
        ):
            with patch.dict(os.environ, {}, clear=True):
                self.assertEqual(
                    load_generation_max_ai_attempts(),
                    5,
                )

            with patch.dict(
                os.environ,
                {variable: "20"},
                clear=True,
            ):
                self.assertEqual(
                    load_generation_max_ai_attempts(),
                    20,
                )

    def test_invalid_limits_are_rejected(self):
        variable = "GENERATION_MAX_AI_ATTEMPTS_PER_ARTICLE"

        with patch("app.config.dotenv_values", return_value={}):
            for value in ("0", "-1", "1.5", "true", "1001"):
                with self.subTest(value=value):
                    with patch.dict(
                        os.environ,
                        {variable: value},
                        clear=True,
                    ):
                        with self.assertRaises(ConfigurationError):
                            load_generation_max_ai_attempts()