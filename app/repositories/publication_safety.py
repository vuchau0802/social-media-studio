from dataclasses import dataclass


UNRESOLVED_MASTODON_DISPATCH_SQL = """
    COALESCE((SELECT adapter FROM job_publishers WHERE job_id = jobs.id), jobs.platform) = 'mastodon'
    AND EXISTS (
        SELECT 1 FROM publish_attempts AS attempts
        WHERE attempts.job_id = jobs.id AND attempts.dispatch_started_at IS NOT NULL
          AND NOT (attempts.outcome = 'failed' AND attempts.publication_excluded = 1)
    )
"""


def has_unresolved_mastodon_dispatch(connection, job_id: int) -> bool:
    """Every dispatch needs durable no-publication evidence to allow another send."""
    return connection.execute(
        f"""
        SELECT 1 FROM publish_jobs AS jobs
        WHERE jobs.id = ?
          AND {UNRESOLVED_MASTODON_DISPATCH_SQL}
        """,
        (job_id,),
    ).fetchone() is not None


def has_conflicting_variant_job(connection, job) -> bool:
    """Fence legacy duplicates, including dispatches made by a newer job."""
    return connection.execute(
        f"""SELECT 1 FROM publish_jobs AS jobs
           WHERE jobs.variant_id = ? AND jobs.id != ?
             AND ((jobs.id < ? AND jobs.status != 'reconciled')
                  OR jobs.status = 'published'
                  OR ({UNRESOLVED_MASTODON_DISPATCH_SQL})) LIMIT 1""",
        (job["variant_id"], job["id"], job["id"]),
    ).fetchone() is not None


JOB_VERIFICATION_FIELDS = (
    "id", "variant_id", "account_id", "platform", "adapter", "text",
    "scheduled_at", "idempotency_key", "status",
)
ATTEMPT_VERIFICATION_FIELDS = (
    "id", "dispatch_started_at", "finished_at", "outcome",
    "publication_excluded", "error", "failure_kind",
)


@dataclass(frozen=True)
class VerifiedPublication:
    job_snapshot: tuple
    attempts_snapshot: tuple
    attempt_id: int
    provider_post_id: str
    url: str
    server_url: str
    provider_account_id: str
    checked_at: str


def job_snapshot(job) -> tuple:
    return tuple(job[key] for key in JOB_VERIFICATION_FIELDS)


def attempts_snapshot(attempts) -> tuple:
    return tuple(tuple(row[key] for key in ATTEMPT_VERIFICATION_FIELDS) for row in attempts)
