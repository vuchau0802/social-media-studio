from typing import Literal

from fastapi import APIRouter, HTTPException, Path, Query

from app.repositories.history import list_publish_history
from app.repositories.mock_publications import find_publication
from app.repositories.jobs import get_publish_summary, list_jobs, resume_blocked_job
from app.services.reconciliation import reconcile_publication
from app.publishers.mastodon_verification import PublicationVerificationError
from app.publishers.errors import ConfigurationError
from app.schemas import JobReconciliation

router = APIRouter(tags=["publishing"])


@router.post("/publish-jobs/{job_id}/resume")
def resume_publish_job(job_id: int = Path(gt=0)):
    try:
        return resume_blocked_job(job_id)
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from None
    except RuntimeError as error:
        raise HTTPException(status_code=409, detail=str(error)) from None

@router.get("/publish-summary")
def publish_summary():
    return get_publish_summary()

@router.get("/mock-publications/{publication_id}")
def get_mock_publication(publication_id: int):
    publication = find_publication(publication_id)

    if publication is None:
        raise HTTPException(
            status_code=404,
            detail="Mock publication not found.",
        )

    return publication


@router.get("/publish-history")
def get_publish_history(
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    job_id: int | None = Query(default=None, gt=0),
    outcome: Literal["started", "success", "failed", "interrupted"] | None = None,
    platform: Literal["mock_x", "mock_linkedin", "mastodon"] | None = None,
):
    return list_publish_history(
        limit=limit, offset=offset, job_id=job_id, outcome=outcome, platform=platform,
    )


@router.get("/publish-jobs")
def get_publish_jobs(
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    status: Literal[
        "pending",
        "processing",
        "published",
        "failed",
        "needs_reconciliation",
        "blocked_configuration",
        "reconciled",
    ] | None = None,
    platform: Literal["mock_x", "mock_linkedin", "mastodon"] | None = None,
):
    return list_jobs(
        limit=limit,
        offset=offset,
        status=status,
        platform=platform,
    )

@router.post("/publish-jobs/{job_id}/reconcile")
def reconcile_publish_job(body: JobReconciliation, job_id: int = Path(gt=0)):
    try:
        return reconcile_publication(
            job_id, body.resolution, body.provider_post_id,
            str(body.url) if body.url else None,
        )
    except PublicationVerificationError as error:
        raise HTTPException(status_code=error.status_code, detail=str(error)) from None
    except ConfigurationError:
        raise HTTPException(status_code=503, detail="Publication verification configuration is unavailable.") from None
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except RuntimeError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
