import io
import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from app import database
from app.config import GeminiBillingSettings
from app.repositories.generation_recovery import recover_stale_generations, reconcile_generation_cost
from app.repositories.generation_usage import reserve_generation, finish_generation, save_generation, generation_summary
from app.repositories.posts import insert_post
from app.services.variants import create_post_variants
from scripts.verify_request_tracing import verify


class GenerationRecoveryTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(setattr, database, "DB_PATH", database.DB_PATH)
        database.DB_PATH = Path(directory.name) / "generation-recovery.db"
        database.init_db()
        self.post = insert_post("Original article.")

    def row(self, sql):
        with database.connect_db() as connection:
            return connection.execute(sql).fetchone()

    def execute(self, sql):
        with database.connect_db() as connection:
            with connection:
                connection.execute(sql)

    def reserve_paid(self):
        return reserve_generation(self.post, "gemini:test-model", 200, 200,
                                  billing_settings=GeminiBillingSettings("paid", 200))

    def age(self):
        self.execute("UPDATE generation_usage SET created_at = datetime('now', '-16 minutes')")

    def test_stale_paid_rows_become_uncertain_without_releasing_unknown_cost(self):
        self.reserve_paid()
        self.age()
        summary = generation_summary(self.post, 200)
        self.assertEqual((summary["pending_count"], summary["uncertain_count"], summary["reserved_micro_usd"]), (0, 1, 200))
        self.assertEqual(summary["ai_attempts"]["used"], 1)
        self.assertEqual(recover_stale_generations(), 0)

    def test_recent_rows_are_not_recovered_or_manually_settled(self):
        usage = self.reserve_paid()
        self.assertEqual(recover_stale_generations(), 0)
        with self.assertRaises(RuntimeError):
            reconcile_generation_cost(usage, 0, "Provider billing checked.")
        self.assertEqual(self.row("SELECT status FROM generation_usage")[0], "reserved")

    def test_stale_templates_release_zero_cost_and_late_save_rolls_back(self):
        usage = reserve_generation(self.post, "template", 0, 0)
        self.age()
        self.assertEqual(recover_stale_generations(), 1)
        self.assertEqual(self.row("SELECT status, charged_micro_usd, generation_outcome FROM generation_usage"), ("completed", 0, "failed"))
        with self.assertRaises(ValueError):
            save_generation(usage, self.post, [{"platform": "mock_x", "text": "Original article."}], actual_micro_usd=0)
        self.assertEqual(self.row("SELECT COUNT(*) FROM variants")[0], 0)

    def test_manual_settlement_is_audited_idempotent_and_does_not_reset_attempt_cap(self):
        usage = self.reserve_paid()
        self.age()
        reconcile_generation_cost(usage, 75, "Provider invoice verified: 75 micro-USD.")
        reconcile_generation_cost(usage, 75, "Provider invoice verified: 75 micro-USD.")
        with self.assertRaises(RuntimeError):
            reconcile_generation_cost(usage, 0, "Different billing statement.")
        self.assertEqual(self.row("SELECT COUNT(*) FROM generation_cost_reconciliations")[0], 1)
        summary = generation_summary(self.post, 200)
        self.assertEqual((summary["spent_micro_usd"], summary["reserved_micro_usd"], summary["ai_attempts"]["used"]), (75, 0, 1))

    def test_accounting_failure_rolls_back_saved_drafts(self):
        usage = self.reserve_paid()
        self.execute("""CREATE TRIGGER reject_accounting BEFORE UPDATE ON generation_usage
                        BEGIN SELECT RAISE(ABORT, 'injected accounting failure'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            save_generation(usage, self.post, [{"platform": "mock_x", "text": "Original article."}])
        self.assertEqual(self.row("SELECT COUNT(*) FROM variants")[0], 0)
        self.assertEqual(self.row("SELECT status FROM generation_usage")[0], "reserved")

    def test_save_cannot_charge_another_articles_reservation(self):
        usage = self.reserve_paid()
        other_post = insert_post("Another article.")
        with self.assertRaises(ValueError):
            save_generation(usage, other_post, [{"platform": "mock_x", "text": "Another article."}])
        self.assertEqual(self.row("SELECT COUNT(*) FROM variants")[0], 0)

    def test_unexpected_template_failure_is_known_zero_cost(self):
        with patch("app.services.variants.get_caption_generator", return_value=("template", Mock())), patch(
            "app.services.variants.generate_variants", side_effect=RuntimeError("unexpected failure"),
        ):
            with self.assertRaises(RuntimeError):
                create_post_variants(self.post)
        self.assertEqual(self.row("SELECT status, charged_micro_usd FROM generation_usage"), ("completed", 0))

    def test_paid_unknown_cost_cannot_be_overridden_without_explicit_evidence(self):
        usage = self.reserve_paid()
        finish_generation(usage, actual_micro_usd=0, generation_outcome="failed")
        self.assertEqual(self.row("SELECT status, charged_micro_usd FROM generation_usage"), ("uncertain", None))

    def test_rejected_manual_evidence_does_not_change_cost(self):
        usage = self.reserve_paid()
        for cost, reason in ((-1, "Provider checked."), (True, "Provider checked."), (0, "guess")):
            with self.subTest(cost=cost, reason=reason), self.assertRaises(ValueError):
                reconcile_generation_cost(usage, cost, reason)
        self.assertEqual(self.row("SELECT status FROM generation_usage")[0], "reserved")


class ScriptBoundaryTests(unittest.TestCase):
    def test_malformed_request_id_raises_the_documented_verification_error(self):
        response = io.BytesIO(b'{"status":"ok"}')
        response.status = 200
        response.headers = {"X-Request-ID": "not-a-uuid"}
        with patch("scripts.verify_request_tracing.urlopen", return_value=response), patch("scripts.verify_request_tracing.subprocess.run") as logs:
            with self.assertRaisesRegex(RuntimeError, "valid UUID4"):
                verify("http://127.0.0.1:8002")
        logs.assert_not_called()

    def test_begin_immediate_handles_missing_or_noninteger_error_codes(self):
        for code in (None, "SQLITE_BUSY"):
            error = sqlite3.OperationalError("database is locked")
            error.sqlite_errorcode = code
            connection = Mock()
            connection.execute.side_effect = [error, None]
            with patch("app.database.time.sleep") as sleep:
                database.begin_immediate(connection)
            sleep.assert_called_once()
