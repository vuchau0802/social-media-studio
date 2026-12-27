import os
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from dotenv import dotenv_values

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DB_PATH = Path(
    os.environ.get("STUDIO_DB_PATH")
    or dotenv_values(PROJECT_ROOT / ".env").get("STUDIO_DB_PATH")
    or "studio.db"
)
DB_PATH = (PROJECT_ROOT / DB_PATH).resolve()


def is_transient_sqlite_error(error: BaseException) -> bool:
    if not isinstance(error, sqlite3.OperationalError):
        return False

    code = getattr(error, "sqlite_errorcode", None)
    if isinstance(code, int):
        return (code & 0xFF) in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}

    # Some constructed exceptions and drivers omit the numeric error code.
    message = str(error).strip().lower()
    return message.startswith((
        "database is locked",
        "database table is locked",
        "database schema is locked",
    ))


def begin_immediate(connection):
    for attempt in range(3):
        try:
            connection.execute("BEGIN IMMEDIATE")
            return
        except sqlite3.OperationalError as error:
            code = getattr(error, "sqlite_errorcode", 0) & 0xFF
            if code not in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED} or attempt == 2:
                raise
            time.sleep(0.05 * (attempt + 1))


@contextmanager
def connect_db():
    connection = sqlite3.connect(DB_PATH)
    try:
        connection.execute("PRAGMA busy_timeout = 5000")
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA journal_mode = WAL")
        yield connection
    finally:
        connection.close()

def init_db():
    with connect_db() as connection:
        with connection:
            begin_immediate(connection)
            connection.execute("""
                CREATE TABLE IF NOT EXISTS posts (
                    id INTEGER PRIMARY KEY,
                    markdown TEXT NOT NULL
                )
            """)

            post_columns = {
                row[1] for row in connection.execute("PRAGMA table_info(posts)")
            }
            if "source_url" not in post_columns:
                connection.execute("ALTER TABLE posts ADD COLUMN source_url TEXT")

            connection.execute("""
                CREATE TABLE IF NOT EXISTS variants (
                    id INTEGER PRIMARY KEY,
                    post_id INTEGER NOT NULL REFERENCES posts(id),
                    platform TEXT NOT NULL,
                    text TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'draft'
                )
            """)

            connection.execute("""
                CREATE TABLE IF NOT EXISTS generation_usage (
                    id INTEGER PRIMARY KEY,
                    post_id INTEGER NOT NULL REFERENCES posts(id),
                    provider TEXT NOT NULL,
                    reserved_micro_usd INTEGER NOT NULL CHECK (reserved_micro_usd >= 0),
                    charged_micro_usd INTEGER CHECK (charged_micro_usd >= 0),
                    status TEXT NOT NULL DEFAULT 'reserved'
                        CHECK (status IN ('reserved', 'completed', 'uncertain')),
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    finished_at TEXT
                )
            """)
            usage_columns = {
                row[1]
                for row in connection.execute(
                    "PRAGMA table_info(generation_usage)"
                )
            }
            for column in (
                "input_tokens", "output_tokens", "thinking_tokens",
                "total_tokens", "cached_input_tokens", "tool_input_tokens",
            ):
                if column not in usage_columns:
                    connection.execute(
                        f"""
                        ALTER TABLE generation_usage
                        ADD COLUMN {column} INTEGER
                        CHECK ({column} BETWEEN 0 AND 1000000000)
                        """
                    )
            for column, definition in (
                ("pricing_snapshot", "TEXT"),
                ("cost_basis", "TEXT NOT NULL DEFAULT 'unknown'"),
                ("usage_metadata_valid", "INTEGER NOT NULL DEFAULT 0 CHECK (usage_metadata_valid IN (0, 1))"),
            ):
                if column not in usage_columns:
                    connection.execute(f"ALTER TABLE generation_usage ADD COLUMN {column} {definition}")
            if "generation_outcome" not in usage_columns:
                connection.execute("""
                    ALTER TABLE generation_usage
                    ADD COLUMN generation_outcome TEXT NOT NULL DEFAULT 'unknown'
                    CHECK (generation_outcome IN (
                        'unknown', 'pending', 'saved', 'rejected',
                        'truncated', 'invalid_response', 'failed'
                    ))
                """)
            connection.execute("""
                CREATE INDEX IF NOT EXISTS idx_generation_usage_post
                ON generation_usage (post_id)
            """)

            connection.execute("""
                CREATE TABLE IF NOT EXISTS publish_jobs (
                    id INTEGER PRIMARY KEY,
                    variant_id INTEGER NOT NULL REFERENCES variants(id),
                    scheduled_at TEXT NOT NULL,
                    platform TEXT NOT NULL,
                    text TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL UNIQUE,
                    status TEXT NOT NULL DEFAULT 'pending',
                    UNIQUE (variant_id, scheduled_at)
                )
            """)

            connection.execute("""
                CREATE TABLE IF NOT EXISTS job_leases (
                    job_id INTEGER PRIMARY KEY REFERENCES publish_jobs(id),
                    token TEXT NOT NULL,
                    expires_at TEXT NOT NULL
                )
            """)

            connection.execute("""
                CREATE TABLE IF NOT EXISTS publish_attempts (
                    id INTEGER PRIMARY KEY,
                    job_id INTEGER NOT NULL REFERENCES publish_jobs(id),
                    lease_token TEXT NOT NULL,
                    started_at TEXT NOT NULL,
                    finished_at TEXT,
                    outcome TEXT NOT NULL DEFAULT 'started'
                        CHECK (outcome IN (
                            'started', 'success', 'failed', 'interrupted'
                        )),
                    provider_post_id TEXT,
                    url TEXT,
                    error TEXT
                )
            """)

            attempt_columns = {
                row[1] for row in connection.execute("PRAGMA table_info(publish_attempts)")
            }
            if "dispatch_started_at" not in attempt_columns:
                connection.execute(
                    "ALTER TABLE publish_attempts ADD COLUMN dispatch_started_at TEXT"
                )
                # Older unfinished attempts have an unknown dispatch boundary.
                connection.execute(
                    """
                    UPDATE publish_attempts SET dispatch_started_at = started_at
                    WHERE outcome = 'started'
                    """
                )
            if "failure_kind" not in attempt_columns:
                connection.execute(
                    "ALTER TABLE publish_attempts ADD COLUMN failure_kind TEXT"
                )
            if "publication_excluded" not in attempt_columns:
                # Do not infer safety from legacy error labels or messages.
                connection.execute("""
                    ALTER TABLE publish_attempts
                    ADD COLUMN publication_excluded INTEGER NOT NULL DEFAULT 0
                    CHECK (publication_excluded IN (0, 1))
                """)
            for column, definition in (
                ("original_error", "TEXT"),
                ("original_failure_kind", "TEXT"),
                ("original_publication_excluded", "INTEGER"),
            ):
                if column not in attempt_columns:
                    connection.execute(f"ALTER TABLE publish_attempts ADD COLUMN {column} {definition}")

            connection.execute("""
                CREATE INDEX IF NOT EXISTS idx_publish_jobs_due
                ON publish_jobs (status, scheduled_at)
            """)

            connection.execute("""
                CREATE INDEX IF NOT EXISTS idx_publish_attempts_job
                ON publish_attempts (job_id, id)
            """)

            connection.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS idx_publish_attempts_success
                ON publish_attempts (job_id)
                WHERE outcome = 'success'
            """)

            connection.execute("""
                CREATE TABLE IF NOT EXISTS mock_publications (
                    id INTEGER PRIMARY KEY,
                    platform TEXT NOT NULL,
                    text TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT (
                        strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                    ),
                    UNIQUE (platform, idempotency_key)
                )
            """)

            connection.execute("""
                CREATE TABLE IF NOT EXISTS job_retry_state (
                    job_id INTEGER PRIMARY KEY REFERENCES publish_jobs(id),
                    next_attempt_at TEXT NOT NULL
                )
            """)

            retry_columns = {
                row[1] for row in connection.execute("PRAGMA table_info(job_retry_state)")
            }
            if "safe_to_retry" not in retry_columns:
                connection.execute(
                    """
                    ALTER TABLE job_retry_state
                    ADD COLUMN safe_to_retry INTEGER NOT NULL DEFAULT 0
                    """
                )

            connection.execute("""
                CREATE TABLE IF NOT EXISTS job_publishers (
                    job_id INTEGER PRIMARY KEY REFERENCES publish_jobs(id),
                    adapter TEXT NOT NULL
                )
            """)

            connection.execute("""
                CREATE TABLE IF NOT EXISTS job_reconciliations (
                    job_id INTEGER PRIMARY KEY REFERENCES publish_jobs(id),
                    resolution TEXT NOT NULL,
                    resolved_at TEXT NOT NULL,
                    provider_post_id TEXT,
                    url TEXT
                )
            """)
            reconciliation_columns = {
                row[1] for row in connection.execute("PRAGMA table_info(job_reconciliations)")
            }
            for column in ("verification_server", "verification_account_id", "verification_checked_at"):
                if column not in reconciliation_columns:
                    connection.execute(f"ALTER TABLE job_reconciliations ADD COLUMN {column} TEXT")

            connection.execute("""
                CREATE TABLE IF NOT EXISTS worker_heartbeats (
                    worker_id TEXT PRIMARY KEY,
                    last_seen REAL NOT NULL
                )
            """)
            connection.execute("""
                CREATE TABLE IF NOT EXISTS job_retry_resets (
                    id INTEGER PRIMARY KEY,
                    job_id INTEGER NOT NULL REFERENCES publish_jobs(id),
                    after_attempt_id INTEGER NOT NULL,
                    resumed_at TEXT NOT NULL
                )
            """)

            connection.execute("""
                CREATE TABLE IF NOT EXISTS connected_accounts (
                    id INTEGER PRIMARY KEY,
                    platform TEXT NOT NULL CHECK (platform = 'mastodon'),
                    server_url TEXT NOT NULL,
                    provider_account_id TEXT NOT NULL,
                    username TEXT NOT NULL,
                    encrypted_token TEXT NOT NULL,
                    connected_at TEXT NOT NULL,
                    UNIQUE (platform, server_url, provider_account_id)
                )
            """)

            connection.execute("""
                CREATE TABLE IF NOT EXISTS oauth_flows (
                    state_hash TEXT PRIMARY KEY,
                    browser_hash TEXT NOT NULL,
                    encrypted_verifier TEXT NOT NULL,
                    server_url TEXT NOT NULL,
                    client_id TEXT NOT NULL,
                    redirect_uri TEXT NOT NULL,
                    expires_at REAL NOT NULL
                )
            """)

            connection.execute("""
                CREATE INDEX IF NOT EXISTS idx_oauth_flows_expiry
                ON oauth_flows (expires_at)
            """)

            job_columns = {
                row[1]
                for row in connection.execute("PRAGMA table_info(publish_jobs)")
            }
            if "account_id" not in job_columns:
                connection.execute("""
                    ALTER TABLE publish_jobs
                    ADD COLUMN account_id INTEGER
                    REFERENCES connected_accounts(id)
                """)

            account_columns = {
                row[1]
                for row in connection.execute(
                    "PRAGMA table_info(connected_accounts)"
                )
            }
            if "connection_status" not in account_columns:
                connection.execute("""
                    ALTER TABLE connected_accounts
                    ADD COLUMN connection_status TEXT NOT NULL
                    DEFAULT 'active'
                    CHECK (
                        connection_status IN (
                            'active', 'revocation_pending', 'revoked'
                        )
                    )
                """)
            connection.execute("""
                CREATE TABLE IF NOT EXISTS account_revocation_retries (
                    account_id INTEGER PRIMARY KEY REFERENCES connected_accounts(id) ON DELETE CASCADE,
                    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
                    first_started_at TEXT NOT NULL,
                    next_attempt_at TEXT,
                    lease_token TEXT,
                    lease_expires_at TEXT,
                    paused INTEGER NOT NULL DEFAULT 0 CHECK (paused IN (0, 1)),
                    failure_kind TEXT,
                    provider_not_before TEXT
                )
            """)
            revocation_columns = {
                row[1] for row in connection.execute("PRAGMA table_info(account_revocation_retries)")
            }
            if "provider_not_before" not in revocation_columns:
                connection.execute("ALTER TABLE account_revocation_retries ADD COLUMN provider_not_before TEXT")
            connection.execute("""
                CREATE TABLE IF NOT EXISTS account_revocation_resets (
                    id INTEGER PRIMARY KEY,
                    account_id INTEGER NOT NULL REFERENCES connected_accounts(id) ON DELETE CASCADE,
                    attempts_before INTEGER NOT NULL,
                    resumed_at TEXT NOT NULL
                )
            """)
            connection.execute("""
                CREATE TABLE IF NOT EXISTS account_revocation_attempts (
                    id INTEGER PRIMARY KEY,
                    account_id INTEGER NOT NULL REFERENCES connected_accounts(id) ON DELETE CASCADE,
                    lease_token TEXT NOT NULL UNIQUE,
                    started_at TEXT NOT NULL,
                    finished_at TEXT,
                    outcome TEXT NOT NULL DEFAULT 'started',
                    failure_kind TEXT
                )
            """)
