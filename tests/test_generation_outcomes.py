import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from app import database
from app.repositories.generation_usage import (
    finish_generation, list_generation_usage, reserve_generation,
)
from app.repositories.posts import insert_post


class GenerationOutcomeTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(setattr, database, "DB_PATH", database.DB_PATH)
        database.DB_PATH = Path(directory.name) / "outcomes.db"
        database.init_db()
        self.post_id = insert_post("Original source.")

    def test_partial_counts_survive_reinitialization_and_idempotent_finish(self):
        usage_id = reserve_generation(self.post_id, "gemini:test", 0, 0)
        for _ in range(2):
            finish_generation(
                usage_id, token_usage=(None, 0, 12),
                generation_outcome="truncated",
            )
        database.init_db()
        row = list_generation_usage(self.post_id)[0]
        self.assertEqual(row["generation_outcome"], "truncated")
        self.assertEqual(row["status"], "uncertain")
        self.assertIsNone(row["charged_micro_usd"])
        self.assertIsNone(row["input_tokens"])
        self.assertEqual(row["output_tokens"], 0)
        self.assertEqual(row["thinking_tokens"], 12)

    def test_finalized_outcome_cannot_be_rewritten_as_saved(self):
        usage_id = reserve_generation(self.post_id, "gemini:test", 0, 0)
        finish_generation(usage_id, actual_micro_usd=0, generation_outcome="rejected")
        with self.assertRaises(ValueError):
            finish_generation(usage_id, actual_micro_usd=0, generation_outcome="saved")
        self.assertEqual(list_generation_usage(self.post_id)[0]["generation_outcome"], "rejected")

    def test_unfinished_attempt_is_pending_after_restart(self):
        reserve_generation(self.post_id, "gemini:test", 0, 0)
        database.init_db()
        row = list_generation_usage(self.post_id)[0]
        self.assertEqual(row["generation_outcome"], "pending")
        self.assertEqual(row["status"], "reserved")

    def test_invalid_outcome_does_not_finalize_attempt(self):
        usage_id = reserve_generation(self.post_id, "gemini:test", 0, 0)
        with self.assertRaises(ValueError):
            finish_generation(usage_id, actual_micro_usd=0, generation_outcome="success")
        self.assertEqual(list_generation_usage(self.post_id)[0]["generation_outcome"], "pending")

    def test_legacy_completion_migrates_to_unknown_not_saved(self):
        with database.connect_db() as connection:
            with connection:
                connection.execute("DROP TABLE schema_migrations")
                connection.execute("DROP TABLE generation_usage")
                connection.execute("""
                    CREATE TABLE generation_usage (
                        id INTEGER PRIMARY KEY, post_id INTEGER, provider TEXT,
                        reserved_micro_usd INTEGER, charged_micro_usd INTEGER,
                        status TEXT, created_at TEXT, finished_at TEXT
                    )
                """)
                connection.execute("""
                    INSERT INTO generation_usage VALUES
                        (1, ?, 'gemini:legacy', 0, 0, 'completed',
                         CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
                """, (self.post_id,))
        database.init_db()
        database.init_db()
        row = list_generation_usage(self.post_id)[0]
        self.assertEqual(row["generation_outcome"], "unknown")
        self.assertEqual(row["status"], "completed")
        self.assertIsNone(row["input_tokens"])
        self.assertIsNone(row["output_tokens"])
        self.assertIsNone(row["thinking_tokens"])
