import sqlite3
from datetime import datetime, timezone
from uuid import uuid4

from app.database import begin_immediate, connect_db
from app.config import resolve_publisher
from app.repositories.publication_safety import (
    VerifiedPublication, attempts_snapshot, job_snapshot, has_unresolved_mastodon_dispatch,
)


def insert_job(
    variant_id: int,
    scheduled_at: str,
    *,
    account_id: int | None = None,
) -> dict:
    if account_id is not None and (
        type(account_id) is not int or account_id <= 0
    ):
        raise ValueError("Invalid connected account ID.")

    with connect_db() as connection:
        connection.row_factory = sqlite3.Row

        with connection:
            begin_immediate(connection)

            variant = connection.execute(
                "SELECT * FROM variants WHERE id = ?",
                (variant_id,),
            ).fetchone()

            if variant is None:
                raise LookupError("Variant not found.")

            if variant["status"] != "approved":
                raise RuntimeError("Only approved variants can be scheduled.")

            # Protect records reconciled through the old unchecked negative path.
            legacy_jobs = connection.execute(
                """SELECT id FROM publish_jobs
                   WHERE variant_id = ? AND status = 'reconciled'""",
                (variant_id,),
            ).fetchall()
            if any(has_unresolved_mastodon_dispatch(connection, row["id"]) for row in legacy_jobs):
                raise RuntimeError(
                    "An earlier Mastodon job was dispatched. Its negative reconciliation "
                    "cannot authorize a new scheduled send."
                )

            unresolved = connection.execute(
                """
                SELECT id FROM publish_jobs
                WHERE variant_id = ?
                  AND status IN ('failed', 'needs_reconciliation', 'blocked_configuration')
                LIMIT 1
                """,
                (variant_id,),
            ).fetchone()
            if unresolved is not None:
                raise RuntimeError("Reconcile the existing failed or blocked job before scheduling again.")

            existing = connection.execute(
                """SELECT id FROM publish_jobs WHERE variant_id = ?
                   AND status IN ('pending', 'processing', 'published')
                   AND scheduled_at != ? LIMIT 1""",
                (variant_id, scheduled_at),
            ).fetchone()
            if existing is not None:
                raise RuntimeError("This variant already has a scheduled or published job.")

            inserted = connection.execute(
                """
                INSERT INTO publish_jobs (
                    variant_id, scheduled_at, platform, text, idempotency_key
                )
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT (variant_id, scheduled_at) DO NOTHING
                """,
                (
                    variant_id,
                    scheduled_at,
                    variant["platform"],
                    variant["text"],
                    str(uuid4()),
                ),
            )

            job = connection.execute(
                """
                SELECT *
                FROM publish_jobs
                WHERE variant_id = ? AND scheduled_at = ?
                """,
                (variant_id, scheduled_at),
            ).fetchone()

            if inserted.rowcount == 1:
                adapter = resolve_publisher(variant["platform"])

                if account_id is not None:
                    if variant["platform"] != "mastodon" or adapter != "mastodon":
                        raise ValueError(
                            "Connected accounts require a Mastodon variant "
                            "and the Mastodon adapter."
                        )

                    account = connection.execute(
                        """
                        SELECT platform, connection_status
                        FROM connected_accounts
                        WHERE id = ?
                        """,
                        (account_id,),
                    ).fetchone()

                    if account is None:
                        raise LookupError("Connected account not found.")

                    if account["connection_status"] != "active":
                            raise RuntimeError(
                            "Connected account is not active. "
                            "Finish revocation or reconnect before scheduling."
                        )

                    if account["platform"] != "mastodon":
                        raise ValueError("Invalid connected account platform.")

                    connection.execute(
                        "UPDATE publish_jobs SET account_id = ? WHERE id = ?",
                        (account_id, job["id"]),
                    )
            else:
                adapter = job["platform"]

                if job["account_id"] != account_id:
                    raise RuntimeError(
                        "This scheduled slot already uses a different account."
                    )

            connection.execute(
                """
                INSERT INTO job_publishers (job_id, adapter)
                VALUES (?, ?)
                ON CONFLICT (job_id) DO NOTHING
                """,
                (job["id"], adapter),
            )

            saved_adapter = connection.execute(
                "SELECT adapter FROM job_publishers WHERE job_id = ?",
                (job["id"],),
            ).fetchone()[0]

            return {
                **dict(job),
                "adapter": saved_adapter,
                "account_id": account_id,
            }


def reconciliation_context(job_id: int) -> dict:
    """Capture a consistent snapshot, then release the DB before provider lookups."""
    with connect_db() as connection:
        connection.row_factory = sqlite3.Row
        with connection:
            connection.execute("BEGIN")
            row = connection.execute(
                """SELECT jobs.*, COALESCE(publishers.adapter, jobs.platform) AS adapter
                   FROM publish_jobs AS jobs
                   LEFT JOIN job_publishers AS publishers ON publishers.job_id = jobs.id
                   WHERE jobs.id = ?""", (job_id,),
            ).fetchone()
            if row is None:
                raise LookupError("Publish job not found.")
            attempts = connection.execute(
                "SELECT * FROM publish_attempts WHERE job_id = ? ORDER BY id", (job_id,),
            ).fetchall()
            previous = connection.execute(
                "SELECT * FROM job_reconciliations WHERE job_id = ?", (job_id,),
            ).fetchone()
            return {
                **dict(row),
                "attempts": [dict(attempt) for attempt in attempts],
                "previous": dict(previous) if previous else None,
            }


def reconcile_job(
    job_id: int, resolution: str,
    provider_post_id: str | None = None, url: str | None = None,
    *, verification: VerifiedPublication | None = None,
) -> dict:
    if resolution not in {"published", "not_published"}:
        raise ValueError("Invalid reconciliation resolution.")
    if resolution == "published" and (not provider_post_id or not url):
        raise ValueError("Published reconciliation requires a provider post ID and URL.")
    if resolution == "not_published" and (provider_post_id or url):
        raise ValueError("A not_published resolution must omit published post details.")

    with connect_db() as connection:
        connection.row_factory = sqlite3.Row
        with connection:
            begin_immediate(connection)
            job = connection.execute(
                "SELECT * FROM publish_jobs WHERE id = ?", (job_id,),
            ).fetchone()
            if job is None:
                raise LookupError("Publish job not found.")

            if resolution == "not_published":
                if has_unresolved_mastodon_dispatch(connection, job_id):
                    raise RuntimeError(
                        "A dispatched Mastodon job with an unresolved outcome cannot be reconciled as not_published. "
                        "Keep it blocked until its provider outcome can be verified; "
                        "a new send could duplicate the original publication."
                    )
                if connection.execute(
                    "SELECT 1 FROM publish_attempts WHERE job_id = ? AND outcome = 'success'",
                    (job_id,),
                ).fetchone() is not None:
                    raise RuntimeError("A job with a successful attempt cannot be marked not_published.")

            previous = connection.execute(
                "SELECT * FROM job_reconciliations WHERE job_id = ?", (job_id,),
            ).fetchone()
            if previous is not None:
                if (previous["resolution"], previous["provider_post_id"], previous["url"]) != (
                    resolution, provider_post_id, url,
                ):
                    raise RuntimeError("This job already has a different reconciliation.")
                return dict(previous)

            if job["status"] not in {"failed", "needs_reconciliation", "blocked_configuration"}:
                raise RuntimeError("Only failed, blocked, or ambiguous jobs can be reconciled.")

            now = datetime.now(timezone.utc).isoformat(timespec="microseconds")

            if resolution == "published":
                adapter = connection.execute(
                    "SELECT adapter FROM job_publishers WHERE job_id = ?", (job_id,),
                ).fetchone()
                adapter = adapter[0] if adapter else job["platform"]
                attempts = connection.execute(
                    "SELECT * FROM publish_attempts WHERE job_id = ? ORDER BY id", (job_id,),
                ).fetchall()
                dispatched = [row for row in attempts if row["dispatch_started_at"] is not None]
                if not dispatched:
                    if job["status"] == "blocked_configuration":
                        raise RuntimeError("Configuration-blocked jobs without a dispatch cannot be marked published.")
                    raise RuntimeError(
                        "Published reconciliation requires a dispatched attempt."
                    )
                if adapter == "mastodon":
                    if not isinstance(verification, VerifiedPublication):
                        raise RuntimeError("Mastodon publication must be verified with the provider before reconciliation.")
                    if (
                        verification.job_snapshot != job_snapshot({**dict(job), "adapter": adapter})
                        or verification.attempts_snapshot != attempts_snapshot(attempts)
                        or verification.provider_post_id != provider_post_id
                        or verification.url != url
                    ):
                        raise RuntimeError("Job changed during provider verification. Refresh and verify again.")
                    attempt = next((row for row in dispatched if row["id"] == verification.attempt_id), None)
                    if attempt is None:
                        raise RuntimeError("Verified publication requires a matching dispatched attempt.")
                else:
                    eligible = [row for row in dispatched if not row["publication_excluded"]]
                    if not eligible:
                        raise RuntimeError("Published reconciliation conflicts with no-publication evidence.")
                    attempt = eligible[-1]

                if any(row["outcome"] == "success" for row in attempts):
                    raise RuntimeError("This job already has a successful attempt. Refresh its history.")

                connection.execute(
                    """
                    UPDATE publish_attempts
                    SET outcome = 'success', finished_at = ?,
                        provider_post_id = ?, url = ?,
                        original_error = error, original_failure_kind = failure_kind,
                        original_publication_excluded = publication_excluded,
                        error = NULL, failure_kind = NULL, publication_excluded = 0
                    WHERE id = ?
                    """,
                    (now, provider_post_id, url, attempt["id"]),
                )

                connection.execute(
                    "UPDATE variants SET status = 'published' WHERE id = ?",
                    (job["variant_id"],),
                )

            status = "published" if resolution == "published" else "reconciled"
            connection.execute("UPDATE publish_jobs SET status = ? WHERE id = ?", (status, job_id))
            connection.execute("DELETE FROM job_leases WHERE job_id = ?", (job_id,))
            connection.execute("DELETE FROM job_retry_state WHERE job_id = ?", (job_id,))
            connection.execute(
                """
                INSERT INTO job_reconciliations (
                    job_id, resolution, resolved_at, provider_post_id, url,
                    verification_server, verification_account_id, verification_checked_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job_id, resolution, now, provider_post_id, url,
                    verification.server_url if verification else None,
                    verification.provider_account_id if verification else None,
                    verification.checked_at if verification else None,
                ),
            )
            return dict(connection.execute(
                "SELECT * FROM job_reconciliations WHERE job_id = ?", (job_id,),
            ).fetchone())

def list_jobs(
    *,
    limit: int = 20,
    offset: int = 0,
    status: str | None = None,
    platform: str | None = None,
) -> list[dict]:
    if not 1 <= limit <= 100 or offset < 0:
        raise ValueError(
            "Limit must be 1-100 and offset must be non-negative."
        )

    filters = []
    parameters = []

    for column, value in (
        ("jobs.status", status),
        ("jobs.platform", platform),
    ):
        if value is not None:
            filters.append(f"{column} = ?")
            parameters.append(value)

    where = "WHERE " + " AND ".join(filters) if filters else ""

    with connect_db() as connection:
        connection.row_factory = sqlite3.Row
        rows = connection.execute(
            f"""
            SELECT jobs.id, jobs.variant_id, variants.post_id,
                   jobs.account_id,
                   jobs.platform, jobs.text, jobs.scheduled_at,
                   jobs.status,
                   COALESCE(publishers.adapter, jobs.platform) AS adapter,
                   retries.next_attempt_at
            FROM publish_jobs AS jobs
            JOIN variants ON variants.id = jobs.variant_id
            LEFT JOIN job_publishers AS publishers
                ON publishers.job_id = jobs.id
            LEFT JOIN job_retry_state AS retries
                ON retries.job_id = jobs.id
            {where}
            ORDER BY jobs.id DESC
            LIMIT ? OFFSET ?
            """,
            (*parameters, limit, offset),
        ).fetchall()

    return [dict(row) for row in rows]

def resume_blocked_job(job_id: int) -> dict:
    with connect_db() as connection:
        connection.row_factory = sqlite3.Row
        with connection:
            begin_immediate(connection)
            job = connection.execute("SELECT * FROM publish_jobs WHERE id = ?", (job_id,)).fetchone()
            if job is None:
                raise LookupError("Publish job not found.")
            if job["status"] != "blocked_configuration" or connection.execute(
                "SELECT 1 FROM job_retry_state WHERE job_id = ?", (job_id,),
            ).fetchone():
                raise RuntimeError("Only paused configuration retries can be resumed.")
            if has_unresolved_mastodon_dispatch(connection, job_id) or connection.execute(
                "SELECT 1 FROM publish_attempts WHERE job_id = ? AND outcome = 'success'", (job_id,),
            ).fetchone():
                raise RuntimeError("Reconcile the provider outcome before resuming this job.")
            now = datetime.now(timezone.utc).isoformat(timespec="microseconds")
            if connection.execute(
                "SELECT 1 FROM job_leases WHERE job_id = ? AND expires_at > ?", (job_id, now),
            ).fetchone():
                raise RuntimeError("A worker still owns this job.")
            variant = connection.execute("SELECT status FROM variants WHERE id = ?", (job["variant_id"],)).fetchone()
            if variant is None or variant[0] != "approved":
                raise RuntimeError("The variant must still be approved.")
            if job["account_id"] is not None:
                account = connection.execute("SELECT connection_status FROM connected_accounts WHERE id = ?", (job["account_id"],)).fetchone()
                if account is None or account[0] != "active":
                    raise RuntimeError("Reconnect the publishing account before resuming.")
            last_attempt = connection.execute(
                "SELECT COALESCE(MAX(id), 0) FROM publish_attempts WHERE job_id = ?", (job_id,),
            ).fetchone()[0]
            connection.execute(
                "INSERT INTO job_retry_resets (job_id, after_attempt_id, resumed_at) VALUES (?, ?, ?)",
                (job_id, last_attempt, now),
            )
            connection.execute("DELETE FROM job_leases WHERE job_id = ?", (job_id,))
            connection.execute("UPDATE publish_jobs SET status = 'pending' WHERE id = ?", (job_id,))
            return {"id": job_id, "status": "pending", "idempotency_key": job["idempotency_key"]}


def get_publish_summary() -> dict:
    counts = {
        "pending": 0,
        "processing": 0,
        "published": 0,
        "failed": 0,
        "needs_reconciliation": 0,
        "blocked_configuration": 0,
        "reconciled": 0,
    }

    with connect_db() as connection:
        rows = connection.execute(
            """
            SELECT status, COUNT(*)
            FROM publish_jobs
            GROUP BY status
            """
        ).fetchall()

    counts.update(dict(rows))

    return {
        "total": sum(counts.values()),
        "by_status": counts,
        "needs_attention": sum(
            counts[status]
            for status in (
                "failed",
                "needs_reconciliation",
                "blocked_configuration",
            )
        ),
    }
