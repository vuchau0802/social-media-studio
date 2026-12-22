"""Dummy credentials for HTTP tests; authentication still runs normally."""

from app.config import OperatorSettings
from app.main import create_app

TEST_AUTH = ("test-operator", "dummy-operator-password-for-tests-only")
app = create_app(operator_settings=OperatorSettings(*TEST_AUTH))


def verified_publication_for_repository_test(job_id, post_id, url, *, attempt_id=None):
    """Repository unit fixture; HTTP verification is exercised separately."""
    from datetime import datetime, timezone
    from app.repositories.jobs import reconciliation_context
    from app.repositories.publication_safety import VerifiedPublication, job_snapshot, attempts_snapshot
    context = reconciliation_context(job_id)
    dispatched = [row for row in context["attempts"] if row["dispatch_started_at"] is not None]
    attempt = (
        next((row for row in dispatched if row["id"] == attempt_id), None)
        if attempt_id is not None else dispatched[-1]
    )
    if attempt is None:
        raise ValueError("The test verification must reference a dispatched attempt.")
    return VerifiedPublication(
        job_snapshot(context), attempts_snapshot(context["attempts"]), attempt["id"],
        post_id, url, "https://example.org", "test-account", datetime.now(timezone.utc).isoformat(),
    )
