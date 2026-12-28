import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app import database, migrations
from app.config import GeminiBillingSettings
from app.generators.gemini import GeminiTokenUsage
from app.repositories.accounts import load_account_token, save_account
from app.repositories.generation_usage import finish_generation, reserve_generation
from app.repositories.jobs import insert_job
from app.repositories.posts import insert_post
from app.repositories.variants import insert_variants
from app.security.token_cipher import TokenCipher


class DatabaseMigrationTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(setattr, database, "DB_PATH", database.DB_PATH)
        self.path = Path(directory.name) / "migrations.db"
        database.DB_PATH = self.path

    def rows(self, sql):
        with closing(sqlite3.connect(self.path)) as connection:
            return connection.execute(sql).fetchall()

    def test_fresh_database_records_baseline_version(self):
        database.init_db()
        self.assertEqual(self.rows("SELECT version, name FROM schema_migrations"), [(v, name) for v, name, _ in migrations.MIGRATIONS])
        self.assertEqual(self.rows("SELECT COUNT(*) FROM posts"), [(0,)])

    def test_legacy_unfinished_dispatch_migrates_conservatively(self):
        with closing(sqlite3.connect(self.path)) as connection:
            connection.executescript("""
                CREATE TABLE posts (id INTEGER PRIMARY KEY, markdown TEXT NOT NULL);
                CREATE TABLE variants (
                    id INTEGER PRIMARY KEY, post_id INTEGER REFERENCES posts(id),
                    platform TEXT, text TEXT, status TEXT
                );
                CREATE TABLE publish_jobs (
                    id INTEGER PRIMARY KEY, variant_id INTEGER REFERENCES variants(id),
                    scheduled_at TEXT, platform TEXT, text TEXT,
                    idempotency_key TEXT UNIQUE, status TEXT
                );
                CREATE TABLE publish_attempts (
                    id INTEGER PRIMARY KEY, job_id INTEGER REFERENCES publish_jobs(id),
                    lease_token TEXT, started_at TEXT, finished_at TEXT, outcome TEXT,
                    provider_post_id TEXT, url TEXT, error TEXT
                );
                INSERT INTO posts VALUES (1, 'Original article');
                INSERT INTO variants VALUES (1, 1, 'mastodon', 'Original caption', 'approved');
                INSERT INTO publish_jobs VALUES (
                    1, 1, '2026-01-01T00:00:00+00:00', 'mastodon',
                    'Original caption', 'legacy-key', 'processing'
                );
                INSERT INTO publish_attempts VALUES (
                    1, 1, 'legacy-lease', '2026-01-01T00:00:00+00:00',
                    NULL, 'started', NULL, NULL, NULL
                );
            """)
        database.init_db()
        database.init_db()
        self.assertEqual(self.rows("SELECT markdown, source_url FROM posts"), [("Original article", None)])
        self.assertEqual(self.rows("SELECT idempotency_key, status FROM publish_jobs"), [("legacy-key", "processing")])
        self.assertEqual(self.rows("SELECT dispatch_started_at, publication_excluded FROM publish_attempts"), [("2026-01-01T00:00:00+00:00", 0)])
        self.assertEqual(self.rows("SELECT COUNT(*) FROM schema_migrations"), [(len(migrations.MIGRATIONS),)])

    def test_current_unversioned_database_is_adopted_without_rewriting_data(self):
        database.init_db()
        post = insert_post("Original article", "https://example.org/article")
        variant = insert_variants(post, [{"platform": "mock_x", "text": "Original caption"}])[0]
        with database.connect_db() as connection:
            with connection:
                connection.execute("UPDATE variants SET status = 'approved'")
        with patch("app.repositories.jobs.resolve_publisher", return_value="mock_x"):
            insert_job(variant["id"], "2026-01-01T00:00:00+00:00")
        cipher = TokenCipher(AESGCM.generate_key(bit_length=256))
        account = save_account("https://example.social", "123", "demo", "dummy-migration-token", cipher=cipher)
        pricing = GeminiBillingSettings("paid", 200, "test-model", 1_000_000, 200_000, 2_000_000)
        usage = reserve_generation(post, "gemini:test-model", 200, 200, billing_settings=pricing)
        finish_generation(usage, usage_metadata=GeminiTokenUsage(100, 20, 5, 125, 25, 0), generation_outcome="saved")
        queries = (
            "SELECT id, markdown, source_url FROM posts",
            "SELECT id, text, idempotency_key, status FROM publish_jobs",
            "SELECT encrypted_token FROM connected_accounts",
            "SELECT pricing_snapshot, charged_micro_usd, generation_outcome FROM generation_usage",
        )
        before = [self.rows(sql) for sql in queries]
        with database.connect_db() as connection:
            with connection:
                connection.execute("DROP TABLE schema_migrations")
        database.init_db()
        self.assertEqual([self.rows(sql) for sql in queries], before)
        self.assertEqual(load_account_token(account["id"], cipher=cipher), "dummy-migration-token")

    def test_repeated_startup_does_not_reapply_completed_migration(self):
        database.init_db()
        before = self.rows("SELECT * FROM schema_migrations")
        upgrade = Mock(side_effect=AssertionError("Baseline was replayed"))
        with patch.object(migrations, "MIGRATIONS", tuple((v, name, upgrade) for v, name, _ in migrations.MIGRATIONS)):
            database.init_db()
            database.init_db()
        upgrade.assert_not_called()
        self.assertEqual(self.rows("SELECT * FROM schema_migrations"), before)

    def test_next_migration_is_applied_once_in_order(self):
        database.init_db()

        def upgrade(connection):
            connection.execute("CREATE TABLE migration_marker (value INTEGER NOT NULL)")
            connection.execute("INSERT INTO migration_marker VALUES (42)")

        with patch.object(migrations, "MIGRATIONS", migrations.MIGRATIONS + ((3, "test_marker", upgrade),)):
            database.init_db()
            database.init_db()
        self.assertEqual(self.rows("SELECT value FROM migration_marker"), [(42,)])
        self.assertEqual(self.rows("SELECT version FROM schema_migrations ORDER BY version"), [(1,), (2,), (3,)])

    def test_failed_migration_rolls_back_schema_and_ledger_then_can_retry(self):
        database.init_db()
        insert_post("Keep this article")
        fail = True

        def upgrade(connection):
            connection.execute("CREATE TABLE migration_marker (value INTEGER)")
            connection.execute("INSERT INTO migration_marker VALUES (42)")
            if fail:
                raise RuntimeError("Simulated migration failure")

        with patch.object(migrations, "MIGRATIONS", migrations.MIGRATIONS + ((3, "test_marker", upgrade),)):
            with self.assertRaises(RuntimeError):
                database.init_db()
            self.assertEqual(self.rows("SELECT name FROM sqlite_master WHERE name = 'migration_marker'"), [])
            self.assertEqual(self.rows("SELECT version FROM schema_migrations"), [(1,), (2,)])
            self.assertEqual(self.rows("SELECT markdown FROM posts"), [("Keep this article",)])
            fail = False
            database.init_db()
        self.assertEqual(self.rows("SELECT value FROM migration_marker"), [(42,)])

    def test_concurrent_startup_applies_pending_migration_once(self):
        database.init_db()

        def upgrade(connection):
            connection.execute("CREATE TABLE migration_marker (value INTEGER)")
            connection.execute("INSERT INTO migration_marker VALUES (42)")

        with patch.object(migrations, "MIGRATIONS", migrations.MIGRATIONS + ((3, "test_marker", upgrade),)):
            with ThreadPoolExecutor(max_workers=4) as executor:
                list(executor.map(lambda _: database.init_db(), range(4)))
        self.assertEqual(self.rows("SELECT value FROM migration_marker"), [(42,)])
        self.assertEqual(self.rows("SELECT COUNT(*) FROM schema_migrations WHERE version = 3"), [(1,)])

    def test_unknown_versions_names_and_gaps_fail_closed(self):
        database.init_db()
        insert_post("Keep this article")
        upgrade = Mock(side_effect=AssertionError("Unexpected migration execution"))
        with patch.object(migrations, "MIGRATIONS", migrations.MIGRATIONS + ((3, "test_marker", upgrade),)):
            for version, name in ((99, "future"), (1, "wrong_name"), (3, "test_marker")):
                with database.connect_db() as connection:
                    with connection:
                        connection.execute("DELETE FROM schema_migrations")
                        connection.execute("INSERT INTO schema_migrations (version, name) VALUES (?, ?)", (version, name))
                with self.subTest(version=version, name=name), self.assertRaises(RuntimeError):
                    database.init_db()
                self.assertEqual(self.rows("SELECT markdown FROM posts"), [("Keep this article",)])
        upgrade.assert_not_called()
