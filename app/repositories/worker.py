import sqlite3
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from app.database import begin_immediate, connect_db
from app.services.retry_policy import (
    MAX_ATTEMPTS,
    RETRY_WINDOW,
    RetryLimitExceeded,
    next_retry_at,
)
from app.publishers.errors import ConfigurationError
from app.repositories.publication_safety import has_unresolved_mastodon_dispatch

def claim_due_job(lease_seconds: int = 60) -> dict | None:
    if lease_seconds <= 0:
        raise ValueError("Lease duration must be positive.")

    with connect_db() as connection:
        connection.row_factory = sqlite3.Row

        with connection:
            begin_immediate(connection)

            now = datetime.now(timezone.utc)
            now_text = now.isoformat(timespec="microseconds")

            job = connection.execute(
                """
                SELECT jobs.*,
                       COALESCE(publishers.adapter, jobs.platform) AS adapter,
                       COALESCE(retries.safe_to_retry, 0) AS safe_to_retry
                FROM publish_jobs AS jobs
                JOIN variants ON variants.id = jobs.variant_id
                LEFT JOIN job_leases AS leases ON leases.job_id = jobs.id
                LEFT JOIN job_retry_state AS retries ON retries.job_id = jobs.id
                LEFT JOIN job_publishers AS publishers ON publishers.job_id = jobs.id
                WHERE jobs.scheduled_at <= ?
                  AND (
                      retries.job_id IS NULL
                      OR retries.next_attempt_at <= ?
                  )
                  AND variants.status IN ('approved', 'published')
                  AND (
                      jobs.status IN ('pending', 'blocked_configuration')
                      OR (
                          jobs.status = 'processing'
                          AND (
                              leases.job_id IS NULL
                              OR leases.expires_at <= ?
                          )
                      )
                  )
                ORDER BY jobs.scheduled_at, jobs.id
                LIMIT 1
                """,
                (now_text, now_text, now_text),
            ).fetchone()

            if job is None:
                return None

            attempt_stats = connection.execute(
                """
                SELECT COUNT(*), MIN(started_at)
                FROM publish_attempts
                WHERE job_id = ?
                  AND COALESCE(failure_kind, '') NOT IN ('configuration', 'infrastructure')
                """,
                (job["id"],),
            ).fetchone()

            attempt_count = attempt_stats[0]
            first_started_at = attempt_stats[1]
            limit_error = None
            recovery_state = "failed"

            if job["adapter"] == "mastodon" and has_unresolved_mastodon_dispatch(connection, job["id"]):
                recovery_state = "needs_reconciliation"
                limit_error = "Provider outcome unknown after dispatch. Reconcile before retrying."
            elif attempt_count >= MAX_ATTEMPTS:
                limit_error = "Maximum publish attempts reached."
            elif first_started_at is not None and not job["safe_to_retry"]:
                first_started = datetime.fromisoformat(first_started_at)

                if now >= first_started + RETRY_WINDOW:
                    limit_error = (
                        "Retry window exceeded. Reconcile before publishing again."
                    )

            if limit_error is not None:
                connection.execute(
                    """
                    UPDATE publish_attempts
                    SET outcome = 'interrupted', finished_at = ?
                    WHERE job_id = ? AND outcome = 'started'
                    """,
                    (now_text, job["id"]),
                )
                connection.execute(
                    """
                    UPDATE publish_attempts
                    SET error = COALESCE(error || ' ', '') || ?
                    WHERE id = (
                        SELECT MAX(id)
                        FROM publish_attempts
                        WHERE job_id = ?
                    )
                    """,
                    (limit_error, job["id"]),
                )
                connection.execute(
                    "UPDATE publish_jobs SET status = ? WHERE id = ?",
                    (recovery_state, job["id"]),
                )
                connection.execute(
                    "DELETE FROM job_leases WHERE job_id = ?",
                    (job["id"],),
                )
                connection.execute(
                    "DELETE FROM job_retry_state WHERE job_id = ?",
                    (job["id"],),
                )
                return None

            connection.execute(
                """
                INSERT INTO job_publishers (job_id, adapter)
                VALUES (?, ?)
                ON CONFLICT (job_id) DO NOTHING
                """,
                (job["id"], job["adapter"]),
            )

            token = str(uuid4())
            expires_at = (
                now + timedelta(seconds=lease_seconds)
            ).isoformat(timespec="microseconds")

            connection.execute(
                """
                UPDATE publish_attempts
                SET outcome = 'interrupted', finished_at = ?
                WHERE job_id = ? AND outcome = 'started'
                """,
                (now_text, job["id"]),
            )

            connection.execute(
                """
                INSERT INTO job_leases (job_id, token, expires_at)
                VALUES (?, ?, ?)
                ON CONFLICT (job_id) DO UPDATE
                SET token = excluded.token,
                    expires_at = excluded.expires_at
                """,
                (job["id"], token, expires_at),
            )

            connection.execute(
                "UPDATE publish_jobs SET status = 'processing' WHERE id = ?",
                (job["id"],),
            )

            attempt = connection.execute(
                """
                INSERT INTO publish_attempts (
                    job_id, lease_token, started_at
                )
                VALUES (?, ?, ?)
                """,
                (job["id"], token, now_text),
            )

            return {
                **dict(job),
                "status": "processing",
                "lease_token": token,
                "attempt_id": attempt.lastrowid,
            }

def finish_attempt(
    job: dict,
    outcome: str,
    post_id: str | None = None,
    url: str | None = None,
    error: str | None = None,
    *,
    retry_after_seconds: int | None = None,
    safe_to_retry: bool = False,
    failure_state: str = "failed",
    failure_kind: str | None = None,
    publication_excluded: bool = False,
) -> bool:
    if outcome not in {"success", "failed"}:
        raise ValueError("Outcome must be success or failed.")
    if type(publication_excluded) is not bool or (publication_excluded and outcome != "failed"):
        raise ValueError("No-publication evidence is only valid for failed attempts.")
    if publication_excluded and (post_id or url or failure_state == "needs_reconciliation"):
        raise ValueError("No-publication evidence conflicts with the recorded outcome.")
    if retry_after_seconds is not None and outcome != "failed":
        raise ValueError("Only failed attempts can schedule a retry.")
    if failure_state not in {"failed", "blocked_configuration", "needs_reconciliation"}:
        raise ValueError("Invalid failure state.")
    if failure_state == "needs_reconciliation" and retry_after_seconds is not None:
        raise ValueError("Ambiguous outcomes must be reconciled before retrying.")

    with connect_db() as connection:
        with connection:
            begin_immediate(connection)
            now_datetime = datetime.now(timezone.utc)
            now = now_datetime.isoformat(timespec="microseconds")

            current = _owned_attempt(connection, job, now)

            if current is None:
                return False

            job_status = "published" if outcome == "success" else failure_state
            retry_at = None

            if retry_after_seconds is not None:
                attempt_stats = connection.execute(
                    """
                    SELECT COUNT(*), MIN(started_at)
                    FROM publish_attempts
                    WHERE job_id = ?
                      AND COALESCE(failure_kind, '') NOT IN ('configuration', 'infrastructure')
                    """,
                    (job["id"],),
                ).fetchone()

                first_started_at = now_datetime
                if attempt_stats[1]:
                    first_started_at = datetime.fromisoformat(attempt_stats[1])
                attempt_count = max(1, attempt_stats[0])
                if failure_kind in {"configuration", "infrastructure"}:
                    first_started_at = now_datetime
                    attempt_count = 1

                try:
                    retry_at = next_retry_at(
                        first_started_at=first_started_at,
                        attempt_count=attempt_count,
                        requested_delay=retry_after_seconds,
                        now=now_datetime,
                        safe_to_retry=safe_to_retry,
                    )
                except RetryLimitExceeded as limit:
                    error = f"{limit} {error}" if error else str(limit)
                else:
                    job_status = failure_state if failure_state == "blocked_configuration" else "pending"

            connection.execute(
                """
                UPDATE publish_attempts
                SET outcome = ?, finished_at = ?,
                    provider_post_id = ?, url = ?, error = ?, failure_kind = ?,
                    publication_excluded = ?
                WHERE id = ?
                """,
                (
                    outcome,
                    now,
                    post_id,
                    url,
                    error[:500] if error else None,
                    failure_kind,
                    int(publication_excluded),
                    job["attempt_id"],
                ),
            )

            if retry_at is not None:
                connection.execute(
                    """
                    INSERT INTO job_retry_state (job_id, next_attempt_at, safe_to_retry)
                    VALUES (?, ?, ?)
                    ON CONFLICT (job_id) DO UPDATE
                    SET next_attempt_at = excluded.next_attempt_at,
                        safe_to_retry = excluded.safe_to_retry
                    """,
                    (
                        job["id"],
                        retry_at.isoformat(timespec="microseconds"),
                        int(safe_to_retry),
                    ),
                )
            else:
                connection.execute(
                    "DELETE FROM job_retry_state WHERE job_id = ?",
                    (job["id"],),
                )

            connection.execute(
                "UPDATE publish_jobs SET status = ? WHERE id = ?",
                (job_status, job["id"]),
            )

            if outcome == "success":
                connection.execute(
                    "UPDATE variants SET status = 'published' WHERE id = ?",
                    (current[0],),
                )

            connection.execute(
                "DELETE FROM job_leases WHERE job_id = ? AND token = ?",
                (job["id"], job["lease_token"]),
            )

            return True


def _owned_attempt(connection, job: dict, now: str):
    return connection.execute(
        """
        SELECT jobs.variant_id
        FROM publish_jobs AS jobs
        JOIN job_leases AS leases ON leases.job_id = jobs.id
        JOIN publish_attempts AS attempts ON attempts.job_id = jobs.id
        WHERE jobs.id = ? AND jobs.status = 'processing'
          AND leases.token = ? AND leases.expires_at > ?
          AND attempts.id = ? AND attempts.lease_token = leases.token
          AND attempts.outcome = 'started'
        """,
        (job["id"], job["lease_token"], now, job["attempt_id"]),
    ).fetchone()


def mark_dispatch_started(job: dict) -> bool:
    with connect_db() as connection:
        with connection:
            begin_immediate(connection)
            now = datetime.now(timezone.utc).isoformat(timespec="microseconds")
            if _owned_attempt(connection, job, now) is None:
                return False
            account = connection.execute(
                """
                SELECT jobs.account_id, accounts.connection_status
                FROM publish_jobs AS jobs
                LEFT JOIN connected_accounts AS accounts
                    ON accounts.id = jobs.account_id
                WHERE jobs.id = ?
                """,
                (job["id"],),
            ).fetchone()

            if account is None:
                return False

            if account[0] is not None and account[1] != "active":
                raise ConfigurationError(
                    "Connected account is no longer active."
                )

            connection.execute(
                "UPDATE publish_attempts SET dispatch_started_at = ? WHERE id = ?",
                (now, job["attempt_id"]),
            )
            return True
