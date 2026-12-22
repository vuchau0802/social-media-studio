import sqlite3

from app.database import connect_db


def list_publish_history(
    *, limit: int = 50, offset: int = 0, job_id: int | None = None,
    outcome: str | None = None, platform: str | None = None,
) -> list[dict]:
    if not 1 <= limit <= 100 or offset < 0:
        raise ValueError("History limit must be 1-100 and offset must be non-negative.")
    filters = []
    parameters = []
    for column, value in (
        ("attempts.job_id", job_id), ("attempts.outcome", outcome), ("jobs.platform", platform),
    ):
        if value is not None:
            filters.append(f"{column} = ?")
            parameters.append(value)
    where = "WHERE " + " AND ".join(filters) if filters else ""

    with connect_db() as connection:
        connection.row_factory = sqlite3.Row

        rows = connection.execute(
            f"""
            SELECT attempts.id, attempts.job_id, attempts.started_at,
                   attempts.finished_at, attempts.outcome, attempts.provider_post_id,
                   attempts.url, attempts.error, attempts.failure_kind,
                   attempts.original_error, attempts.original_failure_kind,
                   attempts.original_publication_excluded,
                   jobs.variant_id, jobs.platform, jobs.scheduled_at,
                   jobs.account_id,
                   jobs.status AS job_status,
                   COALESCE(publishers.adapter, jobs.platform) AS adapter,
                   reconciliations.resolution, reconciliations.resolved_at,
                   reconciliations.verification_server,
                   reconciliations.verification_account_id,
                   reconciliations.verification_checked_at
            FROM publish_attempts AS attempts
            JOIN publish_jobs AS jobs ON jobs.id = attempts.job_id
            LEFT JOIN job_publishers AS publishers ON publishers.job_id = jobs.id
            LEFT JOIN job_reconciliations AS reconciliations ON reconciliations.job_id = jobs.id
            {where}
            ORDER BY attempts.id DESC
            LIMIT ? OFFSET ?
            """,
            (*parameters, limit, offset),
        ).fetchall()

    return [dict(row) for row in rows]
