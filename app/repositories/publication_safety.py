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
