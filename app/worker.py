import logging
import signal
from threading import Event
import sqlite3
from uuid import uuid4

from app.repositories.heartbeats import record_heartbeat, remove_heartbeat
from app.database import init_db, is_transient_sqlite_error
from app.publishers.errors import (
    AmbiguousPublishError, ConfigurationError, PublishError,
    RetryablePublishError, UnpublishedConfigurationError, public_error_details,
)
from app.publishers.registry import get_publisher
from app.repositories.worker import claim_due_job, finish_attempt, mark_dispatch_started

logger = logging.getLogger(__name__)


def run_once(stop_event: Event | None = None) -> bool:
    if stop_event is not None and stop_event.is_set():
        return False
    job = claim_due_job()

    if job is None:
        return False

    try:
        account_id = job.get("account_id")

        if account_id is None:
            publisher = get_publisher(job["adapter"])
        else:
            publisher = get_publisher(
                job["adapter"],
                account_id=account_id,
            )
    except ValueError as error:
        detail = public_error_details(error)
        finish_attempt(
            job, "failed", error=detail, retry_after_seconds=30,
            safe_to_retry=True, failure_state="blocked_configuration",
            failure_kind="configuration",
        )
        logger.warning("Job %s configuration blocked: %s", job["id"], detail)
        return True
    except Exception as error:
        finish_attempt(
            job, "failed", error=public_error_details(error), retry_after_seconds=30,
            safe_to_retry=True, failure_state="blocked_configuration",
            failure_kind="infrastructure",
        )
        return True

    if stop_event is not None and stop_event.is_set():
        finish_attempt(
            job, "failed", error="Shutdown requested before dispatch.",
            retry_after_seconds=1, safe_to_retry=True, failure_kind="infrastructure",
        )
        return True

    try:
        if not mark_dispatch_started(job):
            return True
    except ConfigurationError as error:
        finish_attempt(
            job,
            "failed",
            error=public_error_details(error),
            retry_after_seconds=30,
            safe_to_retry=True,
            failure_state="blocked_configuration",
            failure_kind="configuration",
        )
        return True

    try:
        result = publisher.publish(
            job["text"],
            job["idempotency_key"],
        )
    except ConfigurationError as error:
        excluded = isinstance(error, UnpublishedConfigurationError)
        if job["adapter"] == "mastodon" and not excluded:
            finish_attempt(
                job, "failed", error=public_error_details(error),
                failure_state="needs_reconciliation", failure_kind="ambiguous",
            )
            return True
        finish_attempt(
            job, "failed", error=public_error_details(error), retry_after_seconds=30,
            safe_to_retry=True, failure_state="blocked_configuration",
            failure_kind="configuration",
            publication_excluded=excluded,
        )
        return True
    except RetryablePublishError as error:
        recorded = finish_attempt(
            job,
            outcome="failed",
            error=public_error_details(error),
            retry_after_seconds=error.retry_after_seconds,
            safe_to_retry=True,
            failure_kind=error.failure_kind,
            publication_excluded=True,
        )
        logger.warning(
            "Job %s retryable failure recorded: %s",
            job["id"],
            recorded,
        )
        return True
    except AmbiguousPublishError as error:
        finish_attempt(
            job, "failed", error=public_error_details(error),
            failure_state="needs_reconciliation", failure_kind="ambiguous",
        )
        logger.warning("Job %s requires provider reconciliation.", job["id"])
        return True
    except PublishError as error:
        finish_attempt(
            job, "failed", error=public_error_details(error),
            failure_kind="provider_rejection",
        )
        return True
    except Exception as error:
        failure_state = "needs_reconciliation" if job["adapter"] == "mastodon" else "failed"
        recorded = finish_attempt(
            job,
            outcome="failed",
            error=public_error_details(error),
            failure_state=failure_state,
            failure_kind="ambiguous",
        )
        logger.error(
            "Job %s publish failed with %s. Recorded: %s",
            job["id"],
            type(error).__name__,
            recorded,
        )
        return True

    recorded = finish_attempt(
        job,
        outcome="success",
        post_id=result.post_id,
        url=result.url,
    )

    if recorded:
        logger.info("Job %s published: %s", job["id"], result.url)
    else:
        logger.warning(
            "Job %s lost its lease before completion was recorded.",
            job["id"],
        )

    return True


def serve_worker(stop_event: Event) -> None:
    worker_id = str(uuid4())
    initialized = False
    heartbeat_registered = False
    retry_delay = 1

    try:
        while not stop_event.is_set():
            try:
                if not initialized:
                    init_db()
                    initialized = True
                    logger.info("Worker started.")

                record_heartbeat(worker_id)
                heartbeat_registered = True

                if not run_once(stop_event):
                    stop_event.wait(2)
            except sqlite3.Error as error:
                if not is_transient_sqlite_error(error):
                    logger.error(
                        "Non-transient SQLite failure (%s); stopping worker.",
                        type(error).__name__,
                    )
                    raise SystemExit(
                        "Worker stopped after a non-transient database failure."
                    ) from None

                logger.warning(
                    "Temporary SQLite contention; retrying after %s seconds.",
                    retry_delay,
                )
                stop_event.wait(retry_delay)
                retry_delay = min(retry_delay * 2, 30)
            else:
                retry_delay = 1
    finally:
        if heartbeat_registered:
            try:
                remove_heartbeat(worker_id)
            except (sqlite3.Error, OSError):
                logger.warning("Could not remove worker heartbeat during shutdown.")
        logger.info("Worker stopped.")


def main():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    stop_event = Event()

    def request_stop(signum, frame):
        stop_event.set()

    signals = [signal.SIGINT, signal.SIGTERM]
    if hasattr(signal, "SIGBREAK"):
        signals.append(signal.SIGBREAK)
    for stop_signal in signals:
        signal.signal(stop_signal, request_stop)

    serve_worker(stop_event)

if __name__ == "__main__":
    main()
