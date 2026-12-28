from datetime import datetime, timedelta, timezone

from app.publishers.mastodon import MastodonPublisher
from app.publishers.mastodon_verification import PublicationVerificationError
from app.publishers.registry import get_publisher
from app.repositories.accounts import find_account
from app.repositories.jobs import reconciliation_context, reconcile_job
from app.repositories.publication_safety import VerifiedPublication, attempts_snapshot, job_snapshot


def reconcile_publication(
    job_id: int, resolution: str,
    provider_post_id: str | None = None, url: str | None = None,
) -> dict:
    if resolution != "published":
        return reconcile_job(job_id, resolution, provider_post_id, url)
    context = reconciliation_context(job_id)
    if context["previous"] is not None or context["adapter"] != "mastodon":
        return reconcile_job(job_id, resolution, provider_post_id, url)
    dispatched = [row for row in context["attempts"] if row["dispatch_started_at"] is not None]
    if not dispatched or context["status"] not in {"failed", "needs_reconciliation", "blocked_configuration"}:
        return reconcile_job(job_id, resolution, provider_post_id, url)

    account_id = context["account_id"]
    account = find_account(account_id) if account_id is not None else None
    if account_id is not None and account is None:
        raise PublicationVerificationError("The job's connected account is unavailable.", 503)
    publisher = get_publisher("mastodon", account_id=account_id) if account_id is not None else get_publisher("mastodon")
    if not isinstance(publisher, MastodonPublisher):
        raise PublicationVerificationError("The job's Mastodon verification adapter is unavailable.", 503)
    if account is not None and publisher.base_url != account["server_url"].rstrip("/"):
        raise PublicationVerificationError("Verification server does not match the job's account.")
    now = datetime.now(timezone.utc)
    receipt = publisher.verify_publication(
        provider_post_id, url, context["text"],
        expected_account_id=account["provider_account_id"] if account else None,
    )
    candidates = []
    for attempt in dispatched:
        try:
            started = datetime.fromisoformat(attempt["dispatch_started_at"])
            # Interrupted attempts may be finalized hours after the request.
            # Publication must match the bounded dispatch interval, not recovery time.
            if not attempt["finished_at"]:
                continue
            latest = started + timedelta(seconds=60)
            finished = min(datetime.fromisoformat(attempt["finished_at"]), latest)
            if started.tzinfo is None or finished.tzinfo is None:
                continue
            if started - timedelta(seconds=60) <= receipt.created_at <= finished + timedelta(seconds=60):
                candidates.append((abs((receipt.created_at - started).total_seconds()), attempt["id"]))
        except (ValueError, TypeError):
            continue
    if receipt.created_at > now + timedelta(seconds=60) or not candidates:
        raise PublicationVerificationError("Publication time does not match any recorded dispatch.")
    verification = VerifiedPublication(
        job_snapshot(context), attempts_snapshot(context["attempts"]), min(candidates)[1],
        receipt.post_id, receipt.url, publisher.base_url, receipt.account_id, now.isoformat(),
    )
    return reconcile_job(job_id, resolution, provider_post_id, url, verification=verification)
