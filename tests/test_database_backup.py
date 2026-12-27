import io
import sqlite3
import unittest
from contextlib import closing, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app import database
from app.config import GeminiBillingSettings
from app.generators.gemini import GeminiTokenUsage
from app.repositories.accounts import load_account_token, save_account
from app.repositories.generation_usage import finish_generation, reserve_generation
from app.repositories.jobs import insert_job
from app.repositories.posts import insert_post
from app.repositories.variants import insert_variants
from app.security.token_cipher import TokenCipher
from app.services.database_backup import backup_database, verify_backup
from scripts.backup_database import main as backup_main
from scripts.verify_backup import main as verify_main


class DatabaseBackupTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.source = self.directory / "studio.db"
        self.backup = self.directory / "backup.db"
        self.addCleanup(setattr, database, "DB_PATH", database.DB_PATH)
        database.DB_PATH = self.source
        database.init_db()
        self.post = insert_post("Review captions before scheduling.", "https://example.org/article")
        variant = insert_variants(self.post, [{"platform": "mock_x", "text": "Review captions before scheduling."}])[0]
        with database.connect_db() as connection:
            with connection:
                connection.execute("UPDATE variants SET status = 'approved'")
        with patch("app.repositories.jobs.resolve_publisher", return_value="mock_x"):
            self.job = insert_job(variant["id"], (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat())
        with database.connect_db() as connection:
            with connection:
                connection.execute(
                    """INSERT INTO publish_attempts
                       (job_id, lease_token, started_at, finished_at, outcome, failure_kind, publication_excluded)
                       VALUES (?, 'backup-fixture-attempt', ?, ?, 'failed', 'configuration', 1)""",
                    (self.job["id"], (datetime.now(timezone.utc) - timedelta(minutes=2)).isoformat(),
                     (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()),
                )
        self.cipher = TokenCipher(AESGCM.generate_key(bit_length=256))
        self.account = save_account("https://example.social", "123", "demo", "dummy-backup-token", cipher=self.cipher)
        pricing = GeminiBillingSettings("paid", 200, "test-model", 1_000_000, 200_000, 2_000_000)
        usage = reserve_generation(self.post, "gemini:test-model", 200, 200, billing_settings=pricing)
        finish_generation(usage, usage_metadata=GeminiTokenUsage(100, 20, 5, 125, 25, 0), generation_outcome="saved")

    def test_online_backup_includes_committed_wal_data(self):
        with closing(sqlite3.connect(self.source)) as writer:
            writer.execute("PRAGMA journal_mode = WAL")
            writer.execute("PRAGMA wal_autocheckpoint = 0")
            with writer:
                writer.execute("INSERT INTO posts (markdown) VALUES ('Committed WAL article')")
            self.assertGreater(Path(str(self.source) + "-wal").stat().st_size, 0)
            counts = backup_database(self.source, self.backup)
            self.assertEqual(counts["posts"], 2)
            with closing(sqlite3.connect(self.backup)) as snapshot:
                self.assertEqual(snapshot.execute("SELECT markdown FROM posts ORDER BY id DESC LIMIT 1").fetchone()[0], "Committed WAL article")

    def test_restore_preserves_records_prices_keys_and_encrypted_accounts(self):
        backup_database(self.source, self.backup)
        result = verify_backup(self.backup, cipher=self.cipher)
        self.assertEqual(result["integrity"], "ok")
        self.assertEqual(result["account_tokens_verified"], 1)
        self.assertEqual(result["row_counts"]["publish_jobs"], 1)
        restored = self.directory / "restored.db"
        backup_database(self.backup, restored)
        with closing(sqlite3.connect(self.source)) as original, closing(sqlite3.connect(restored)) as clone:
            for query in (
                "SELECT id, markdown, source_url FROM posts",
                "SELECT id, text, idempotency_key, scheduled_at, status FROM publish_jobs",
                "SELECT account_id, adapter FROM publish_jobs JOIN job_publishers ON job_id = publish_jobs.id",
                "SELECT encrypted_token FROM connected_accounts",
                "SELECT lease_token, outcome, failure_kind, publication_excluded FROM publish_attempts",
                "SELECT pricing_snapshot, charged_micro_usd, generation_outcome FROM generation_usage",
            ):
                self.assertEqual(original.execute(query).fetchall(), clone.execute(query).fetchall())
        with patch.object(database, "DB_PATH", restored):
            self.assertEqual(load_account_token(self.account["id"], cipher=self.cipher), "dummy-backup-token")

    def test_missing_source_does_not_create_an_empty_database(self):
        missing = self.directory / "missing.db"
        with self.assertRaises(FileNotFoundError):
            backup_database(missing, self.backup)
        self.assertFalse(missing.exists())
        self.assertFalse(self.backup.exists())

    def test_existing_destination_is_never_overwritten(self):
        self.backup.write_bytes(b"existing backup")
        with self.assertRaises(FileExistsError):
            backup_database(self.source, self.backup)
        self.assertEqual(self.backup.read_bytes(), b"existing backup")

    def test_source_cannot_be_its_own_destination(self):
        with self.assertRaises(ValueError):
            backup_database(self.source, self.source)
        with closing(sqlite3.connect(self.source)) as source:
            self.assertEqual(source.execute("SELECT COUNT(*) FROM posts").fetchone()[0], 1)

    def test_corrupt_source_leaves_no_partial_backup(self):
        corrupt = self.directory / "corrupt.db"
        corrupt.write_bytes(b"not a SQLite database")
        with self.assertRaises(sqlite3.DatabaseError):
            backup_database(corrupt, self.backup)
        self.assertFalse(self.backup.exists())
        self.assertEqual(corrupt.read_bytes(), b"not a SQLite database")

    def test_existing_destination_sidecars_are_preserved_and_rejected(self):
        wal = Path(str(self.backup) + "-wal")
        wal.write_bytes(b"existing sidecar")
        with self.assertRaises(FileExistsError):
            backup_database(self.source, self.backup)
        self.assertFalse(self.backup.exists())
        self.assertEqual(wal.read_bytes(), b"existing sidecar")

    def test_verification_never_starts_workers_or_changes_the_backup(self):
        backup_database(self.source, self.backup)
        before = self.backup.read_bytes()
        with patch("app.worker.run_once") as worker, patch("scripts.run.run_application") as launcher:
            verify_backup(self.backup, cipher=self.cipher)
        worker.assert_not_called()
        launcher.assert_not_called()
        self.assertEqual(self.backup.read_bytes(), before)
        self.assertEqual(database.DB_PATH, self.source)
        with closing(sqlite3.connect(self.source)) as connection:
            self.assertEqual(connection.execute("SELECT status FROM publish_jobs").fetchone()[0], "pending")
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM mock_publications").fetchone()[0], 0)

    def test_wrong_key_fails_without_revealing_token(self):
        backup_database(self.source, self.backup)
        wrong = TokenCipher(AESGCM.generate_key(bit_length=256))
        with self.assertRaises(ValueError) as caught:
            verify_backup(self.backup, cipher=wrong)
        self.assertNotIn("dummy-backup-token", str(caught.exception))

    def test_without_key_does_not_claim_token_verification(self):
        backup_database(self.source, self.backup)
        result = verify_backup(self.backup)
        self.assertIsNone(result["account_tokens_verified"])
        self.assertNotIn("dummy-backup-token", str(result))
        self.assertNotIn("encrypted_token", str(result))

    def test_broken_references_fail_integrity_verification(self):
        with closing(sqlite3.connect(self.source)) as connection:
            with connection:
                connection.execute("INSERT INTO variants (post_id, platform, text) VALUES (999, 'mock_x', 'Orphan')")
        with self.assertRaises(ValueError):
            backup_database(self.source, self.backup)
        self.assertFalse(self.backup.exists())

    def test_cli_failures_do_not_print_private_exception_details(self):
        for target, main, args in (
            ("scripts.backup_database.backup_database", backup_main,
             ["--source", str(self.source), "--output", str(self.backup)]),
            ("scripts.verify_backup.verify_backup", verify_main, ["--backup", str(self.backup)]),
        ):
            output = io.StringIO()
            with patch(target, side_effect=ValueError("private exception with dummy-backup-token")), redirect_stdout(output):
                self.assertEqual(main(args), 1)
            self.assertNotIn("private exception", output.getvalue())
            self.assertNotIn("dummy-backup-token", output.getvalue())
