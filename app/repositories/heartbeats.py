import time

from app.database import connect_db

HEARTBEAT_MAX_AGE_SECONDS = 60


def record_heartbeat(worker_id: str) -> None:
    with connect_db() as connection:
        with connection:
            connection.execute(
                """
                INSERT INTO worker_heartbeats (worker_id, last_seen)
                VALUES (?, ?)
                ON CONFLICT (worker_id)
                DO UPDATE SET last_seen = excluded.last_seen
                """,
                (worker_id, time.time()),
            )


def remove_heartbeat(worker_id: str) -> None:
    with connect_db() as connection:
        with connection:
            connection.execute(
                "DELETE FROM worker_heartbeats WHERE worker_id = ?",
                (worker_id,),
            )


def has_active_worker() -> bool:
    now = time.time()

    with connect_db() as connection:
        row = connection.execute(
            """
            SELECT EXISTS (
                SELECT 1 FROM worker_heartbeats
                WHERE last_seen >= ? AND last_seen <= ?
            )
            """,
            (now - HEARTBEAT_MAX_AGE_SECONDS, now + 5),
        ).fetchone()

    return bool(row[0])