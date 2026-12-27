"""Consistent SQLite snapshots and isolated restore verification."""

import os
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from app.security.token_cipher import TokenCipher


_TABLES = (
    "posts", "variants", "publish_jobs", "job_publishers",
    "publish_attempts", "connected_accounts", "generation_usage",
)


def _inspect(connection: sqlite3.Connection) -> dict[str, int]:
    if connection.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise ValueError("Database integrity verification failed.")
    if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise ValueError("Database contains broken references.")
    tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    if not set(_TABLES) <= tables:
        raise ValueError("Database is missing required Social Media Studio tables.")
    return {
        table: connection.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
        for table in _TABLES
    }


def backup_database(source: Path, destination: Path) -> dict[str, int]:
    if Path(destination).is_symlink():
        raise FileExistsError("Backup destination must not be a symlink.")
    source, destination = Path(source).resolve(), Path(destination).resolve()
    if source == destination:
        raise ValueError("Source and backup destination must differ.")
    if not source.is_file():
        raise FileNotFoundError("Source database does not exist.")
    sidecars = [Path(str(destination) + suffix) for suffix in ("-wal", "-shm", "-journal")]
    if any(path.exists() or path.is_symlink() for path in sidecars):
        raise FileExistsError("Destination has existing SQLite sidecar files.")
    destination.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(descriptor)
    try:
        deadline = time.monotonic() + 30

        def progress(status, remaining, total):
            if time.monotonic() > deadline:
                raise TimeoutError("Database snapshot exceeded its time limit.")

        with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as original:
            with closing(sqlite3.connect(destination)) as snapshot:
                original.backup(snapshot, pages=256, progress=progress, sleep=0.05)
                return _inspect(snapshot)
    except BaseException:
        # Only remove the new files owned by this failed operation.
        for path in [destination, *sidecars]:
            path.unlink(missing_ok=True)
        raise


def verify_backup(backup: Path, *, cipher: TokenCipher | None = None) -> dict:
    # The restored file disappears after verification. No application or worker
    # is started, and no production database path is changed.
    with TemporaryDirectory(prefix="studio-restore-check-") as directory:
        restored = Path(directory) / "restored.db"
        counts = backup_database(backup, restored)
        verified = None
        if cipher is not None:
            from app.repositories.accounts import AccountRevocation, decrypt_revocation_token

            verified = 0
            with closing(sqlite3.connect(restored.as_uri() + "?mode=ro", uri=True)) as connection:
                for row in connection.execute(
                    "SELECT id, server_url, provider_account_id, encrypted_token "
                    "FROM connected_accounts WHERE encrypted_token != ''"
                ):
                    try:
                        decrypt_revocation_token(AccountRevocation(*row), cipher=cipher)
                    except ValueError:
                        raise ValueError("Account-token verification failed. Check the original encryption key.") from None
                    verified += 1
        return {"integrity": "ok", "row_counts": counts, "account_tokens_verified": verified}
