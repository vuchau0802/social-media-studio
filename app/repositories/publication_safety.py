from dataclasses import dataclass


def has_unresolved_mastodon_dispatch(connection, job_id: int) -> bool:
    """Every dispatch needs durable no-publication evidence to allow another send."""
    return connection.execute(
        """
        SELECT 1 FROM publish_jobs AS jobs
        LEFT JOIN job_publishers AS publishers ON publishers.job_id = jobs.id
        WHERE jobs.id = ?
          AND COALESCE(publishers.adapter, jobs.platform) = 'mastodon'
          AND EXISTS (
              SELECT 1 FROM publish_attempts AS attempts
              WHERE attempts.job_id = jobs.id
                AND attempts.dispatch_started_at IS NOT NULL
                AND NOT (attempts.outcome = 'failed' AND attempts.publication_excluded = 1)
          )
        """,
        (job_id,),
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
