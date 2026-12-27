import os
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from dotenv import dotenv_values
from app.migrations import apply_migrations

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
            apply_migrations(connection)
