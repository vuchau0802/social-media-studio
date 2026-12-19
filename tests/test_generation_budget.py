import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from app import database
from app.config import load_generation_budget_micro_usd
from app.publishers.errors import ConfigurationError
from app.repositories.generation_usage import (
    GenerationAttemptLimitExceeded,
    GenerationBudgetExceeded, finish_generation, reserve_generation,
)
from app.repositories.posts import insert_post
from app.services.variants import create_post_variants


class GenerationBudgetTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(setattr, database, "DB_PATH", database.DB_PATH)
        database.DB_PATH = Path(directory.name) / "budget.db"
        database.init_db()
        self.post_id = insert_post("A source article.")

    def test_concurrent_reservations_cannot_overspend(self):
        def reserve(_):
            try:
                return reserve_generation(self.post_id, "fake", 60, 100)
            except GenerationBudgetExceeded:
                return None
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(reserve, range(2)))
        self.assertEqual(sum(result is not None for result in results), 1)

    def test_ai_attempt_limit_counts_failures_and_model_changes(self):
        first = reserve_generation(
            self.post_id, "gemini:model-a", 0, 0, max_ai_attempts=2,
        )
        finish_generation(first)
        reserve_generation(
            self.post_id, "gemini:model-b", 0, 0, max_ai_attempts=2,
        )
        with self.assertRaises(GenerationAttemptLimitExceeded):
            reserve_generation(
                self.post_id, "gemini:model-c", 0, 0, max_ai_attempts=2,
            )

    def test_ai_limit_does_not_block_templates_or_other_articles(self):
        reserve_generation(
            self.post_id, "gemini:test", 0, 0, max_ai_attempts=1,
        )
        self.assertIsInstance(
            reserve_generation(
                self.post_id, "template", 0, 0, max_ai_attempts=1,
            ),
            int,
        )
        other = insert_post("Another article.")
        self.assertIsInstance(
            reserve_generation(
                other, "gemini:test", 0, 0, max_ai_attempts=1,
            ),
            int,
        )

    def test_concurrent_ai_requests_cannot_exceed_attempt_limit(self):
        def reserve(_):
            try:
                return reserve_generation(
                    self.post_id, "gemini:test", 0, 0, max_ai_attempts=1,
                )
            except GenerationAttemptLimitExceeded:
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(reserve, range(2)))
        self.assertEqual(sum(result is not None for result in results), 1)

    def test_invalid_ai_attempt_limits_are_rejected(self):
        for limit in (0, -1, True, 1.5, 1001):
            with self.subTest(limit=limit):
                with self.assertRaises(ValueError):
                    reserve_generation(
                        self.post_id, "gemini:test", 0, 0,
                        max_ai_attempts=limit,
                    )

    def test_actual_charge_releases_unused_reservation(self):
        usage_id = reserve_generation(self.post_id, "fake", 80, 100)
        finish_generation(usage_id, actual_micro_usd=20)
        self.assertIsInstance(reserve_generation(self.post_id, "fake", 80, 100), int)
        with self.assertRaises(GenerationBudgetExceeded):
            reserve_generation(self.post_id, "fake", 1, 100)

    def test_uncertain_attempt_keeps_maximum_charge(self):
        usage_id = reserve_generation(self.post_id, "fake", 100, 100)
        finish_generation(usage_id)
        with self.assertRaises(GenerationBudgetExceeded):
            reserve_generation(self.post_id, "fake", 1, 100)

    def test_unfinished_reservation_survives_database_reinitialization(self):
        reserve_generation(self.post_id, "fake", 100, 100)
        database.init_db()
        with self.assertRaises(GenerationBudgetExceeded):
            reserve_generation(self.post_id, "fake", 1, 100)

    def test_finalization_is_idempotent_but_cannot_change_charge(self):
        usage_id = reserve_generation(self.post_id, "fake", 10, 10)
        with self.assertRaises(ValueError):
            finish_generation(usage_id, actual_micro_usd=11)
        finish_generation(usage_id, actual_micro_usd=5)
        finish_generation(usage_id, actual_micro_usd=5)
        with self.assertRaises(ValueError):
            finish_generation(usage_id, actual_micro_usd=0)

    def test_budget_is_separate_for_each_article(self):
        reserve_generation(self.post_id, "fake", 100, 100)
        other = insert_post("Another article.")
        self.assertIsInstance(reserve_generation(other, "fake", 100, 100), int)
        self.assertIsInstance(reserve_generation(self.post_id, "template", 0, 0), int)

    def test_invalid_costs_and_missing_article_are_rejected(self):
        for amount in (-1, True, 1.5, 10**12):
            with self.subTest(amount=amount), self.assertRaises(ValueError):
                reserve_generation(self.post_id, "fake", amount, 100)
        with self.assertRaises(LookupError):
            reserve_generation(999, "fake", 1, 100)

    def test_configuration_precedence_and_invalid_values(self):
        with patch("app.config.dotenv_values", return_value={"GENERATION_BUDGET_MICRO_USD": "25"}):
            with patch.dict(os.environ, {"GENERATION_BUDGET_MICRO_USD": "50"}):
                self.assertEqual(load_generation_budget_micro_usd(), 50)
            for value in ("-1", "1.5", "NaN", "1000000000000"):
                with patch.dict(os.environ, {"GENERATION_BUDGET_MICRO_USD": value}):
                    with self.subTest(value=value), self.assertRaises(ConfigurationError):
                        load_generation_budget_micro_usd()

    def test_template_generation_records_zero_cost(self):
        with patch.dict(os.environ, {"GENERATION_BUDGET_MICRO_USD": "0"}):
            self.assertEqual(len(create_post_variants(self.post_id)), 3)
        with database.connect_db() as connection:
            rows = connection.execute(
                "SELECT provider, reserved_micro_usd, charged_micro_usd, status FROM generation_usage"
            ).fetchall()
        self.assertEqual(rows, [("template", 0, 0, "completed")])

    def test_token_counts_are_persisted(self):
        usage_id = reserve_generation(
            self.post_id, "fake", 0, 0
        )
        finish_generation(
            usage_id,
            actual_micro_usd=0,
            token_usage=(120, 80, 30),
        )

        database.init_db()

        with database.connect_db() as connection:
            row = connection.execute(
                """
                SELECT input_tokens, output_tokens, thinking_tokens
                FROM generation_usage WHERE id = ?
                """,
                (usage_id,),
            ).fetchone()

        self.assertEqual(row, (120, 80, 30))

    def test_missing_token_metadata_remains_unknown(self):
        usage_id = reserve_generation(
            self.post_id, "fake", 0, 0
        )
        finish_generation(usage_id, actual_micro_usd=0)

        with database.connect_db() as connection:
            row = connection.execute(
                """
                SELECT input_tokens, output_tokens, thinking_tokens
                FROM generation_usage WHERE id = ?
                """,
                (usage_id,),
            ).fetchone()

        self.assertEqual(row, (None, None, None))

    def test_invalid_token_counts_do_not_finalize_usage(self):
        usage_id = reserve_generation(
            self.post_id, "fake", 0, 0
        )

        for tokens in (
            (-1, 0, 0),
            (True, 0, 0),
            (1.5, 0, 0),
            (1_000_000_001, 0, 0),
            (1, 2),
        ):
            with self.subTest(tokens=tokens):
                with self.assertRaises(ValueError):
                    finish_generation(
                        usage_id,
                        actual_micro_usd=0,
                        token_usage=tokens,
                    )

        finish_generation(
            usage_id,
            actual_micro_usd=0,
            token_usage=(1, 2, 0),
        )

    def test_finalized_token_counts_cannot_be_overwritten(self):
        usage_id = reserve_generation(
            self.post_id, "fake", 0, 0
        )

        for _ in range(2):
            finish_generation(
                usage_id,
                actual_micro_usd=0,
                token_usage=(120, 80, 0),
            )

        with self.assertRaises(ValueError):
            finish_generation(
                usage_id,
                actual_micro_usd=0,
                token_usage=(0, 0, 0),
            )
