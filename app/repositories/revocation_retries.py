import math
import sqlite3
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from app.database import begin_immediate, connect_db
from app.services.retry_policy import MAX_ATTEMPTS, RETRY_WINDOW, RetryLimitExceeded, next_retry_at


class RevocationRetryBlocked(RuntimeError):
    def __init__(self, message, *, status_code=409, retry_after=None):
        super().__init__(message)
        self.status_code = status_code
        self.retry_after = retry_after


def claim_revocation_retry(connection, account_id: int, now: datetime) -> str:
    state = connection.execute(
        "SELECT * FROM account_revocation_retries WHERE account_id = ?", (account_id,),
    ).fetchone()
    if state is not None:
        if state["provider_not_before"] and datetime.fromisoformat(state["provider_not_before"]) > now:
            delay = math.ceil((datetime.fromisoformat(state["provider_not_before"]) - now).total_seconds())
            raise RevocationRetryBlocked("Provider revocation cooldown has not expired.", status_code=429, retry_after=delay)
        if state["paused"]:
            raise RevocationRetryBlocked("Revocation is paused. Correct settings or provider errors, then explicitly resume.")
        if state["lease_expires_at"] and datetime.fromisoformat(state["lease_expires_at"]) > now:
            delay = math.ceil((datetime.fromisoformat(state["lease_expires_at"]) - now).total_seconds())
            raise RevocationRetryBlocked("Revocation is already in progress.", retry_after=delay)
        if state["attempts"] >= MAX_ATTEMPTS or now >= datetime.fromisoformat(state["first_started_at"]) + RETRY_WINDOW:
            if state["lease_token"]:
                connection.execute(
                    "UPDATE account_revocation_attempts SET outcome = 'interrupted', finished_at = ? "
                    "WHERE lease_token = ? AND outcome = 'started'", (now.isoformat(), state["lease_token"]),
                )
            connection.execute(
                "UPDATE account_revocation_retries SET paused = 1, next_attempt_at = NULL, "
                "lease_token = NULL, lease_expires_at = NULL WHERE account_id = ?", (account_id,),
            )
            raise RevocationRetryBlocked("Revocation retry limit reached. Explicitly resume after checking the provider.")
        if state["next_attempt_at"] and datetime.fromisoformat(state["next_attempt_at"]) > now:
            delay = math.ceil((datetime.fromisoformat(state["next_attempt_at"]) - now).total_seconds())
            raise RevocationRetryBlocked("Revocation retry is not due yet.", status_code=429, retry_after=delay)
        if state["lease_token"]:
            connection.execute(
                "UPDATE account_revocation_attempts SET outcome = 'interrupted', finished_at = ? "
                "WHERE lease_token = ? AND outcome = 'started'", (now.isoformat(), state["lease_token"]),
            )
    token = str(uuid4())
    connection.execute(
        """INSERT INTO account_revocation_retries
           (account_id, attempts, first_started_at, lease_token, lease_expires_at)
           VALUES (?, 1, ?, ?, ?)
           ON CONFLICT(account_id) DO UPDATE SET
             attempts = attempts + 1, lease_token = excluded.lease_token,
             lease_expires_at = excluded.lease_expires_at, next_attempt_at = NULL,
             provider_not_before = NULL""",
        (account_id, now.isoformat(), token, (now + timedelta(seconds=60)).isoformat()),
    )
    connection.execute(
        "INSERT INTO account_revocation_attempts (account_id, lease_token, started_at) VALUES (?, ?, ?)",
        (account_id, token, now.isoformat()),
    )
    return token


def fail_revocation(revocation, *, failure_kind: str, permanent=False, delay=30) -> bool:
    with connect_db() as connection:
        connection.row_factory = sqlite3.Row
        with connection:
            begin_immediate(connection)
            now = datetime.now(timezone.utc)
            state = connection.execute(
                """SELECT retries.* FROM account_revocation_retries AS retries
                   JOIN connected_accounts AS accounts ON accounts.id = retries.account_id
                   WHERE retries.account_id = ? AND retries.lease_token = ?
                     AND accounts.connection_status = 'revocation_pending'
                     AND accounts.encrypted_token = ?""",
                (revocation.account_id, revocation.attempt_token, revocation.encrypted_token),
            ).fetchone()
            if state is None or not state["lease_expires_at"]:
                return False
            # A late permanent rejection still pauses the matching claim. A
            # replacement claim has a different token and cannot be changed.
            if datetime.fromisoformat(state["lease_expires_at"]) <= now and not permanent:
                return False
            next_at = None
            provider_not_before = None
            if failure_kind == "rate_limited":
                try:
                    provider_not_before = (now + timedelta(seconds=delay)).isoformat()
                except OverflowError:
                    provider_not_before = datetime.max.replace(tzinfo=timezone.utc).isoformat()
            if not permanent:
                try:
                    next_at = next_retry_at(
                        first_started_at=datetime.fromisoformat(state["first_started_at"]),
                        attempt_count=state["attempts"], requested_delay=delay, now=now,
                    ).isoformat()
                except RetryLimitExceeded:
                    pass
            connection.execute(
                "UPDATE account_revocation_retries SET next_attempt_at = ?, paused = ?, "
                "failure_kind = ?, provider_not_before = ?, lease_token = NULL, lease_expires_at = NULL WHERE account_id = ?",
                (next_at, int(next_at is None), failure_kind, provider_not_before, revocation.account_id),
            )
            connection.execute(
                "UPDATE account_revocation_attempts SET outcome = 'failed', finished_at = ?, failure_kind = ? "
                "WHERE lease_token = ? AND outcome = 'started'",
                (now.isoformat(), failure_kind, revocation.attempt_token),
            )
            return True


def revocation_status(connection, account_id: int) -> dict:
    state = connection.execute(
        "SELECT attempts, paused, COALESCE(next_attempt_at, provider_not_before) "
        "FROM account_revocation_retries WHERE account_id = ?",
        (account_id,),
    ).fetchone()
    return {
        "revocation_attempts": state[0] if state else 0,
        "revocation_paused": bool(state[1]) if state else False,
        "revocation_next_attempt_at": state[2] if state else None,
    }


def resume_account_revocation(account_id: int) -> dict:
    with connect_db() as connection:
        connection.row_factory = sqlite3.Row
        with connection:
            begin_immediate(connection)
            account = connection.execute(
                "SELECT connection_status FROM connected_accounts WHERE id = ?", (account_id,),
            ).fetchone()
            if account is None:
                raise LookupError("Connected account not found.")
            state = connection.execute(
                "SELECT * FROM account_revocation_retries WHERE account_id = ?", (account_id,),
            ).fetchone()
            if account[0] != "revocation_pending" or state is None or not state["paused"]:
                raise RevocationRetryBlocked("Only paused revocation can be resumed.")
            now_datetime = datetime.now(timezone.utc)
            if state["provider_not_before"] and datetime.fromisoformat(state["provider_not_before"]) > now_datetime:
                delay = math.ceil((datetime.fromisoformat(state["provider_not_before"]) - now_datetime).total_seconds())
                raise RevocationRetryBlocked("Provider revocation cooldown has not expired.", status_code=429, retry_after=delay)
            now = datetime.now(timezone.utc).isoformat()
            connection.execute(
                "INSERT INTO account_revocation_resets (account_id, attempts_before, resumed_at) VALUES (?, ?, ?)",
                (account_id, state["attempts"], now),
            )
            connection.execute(
                "UPDATE account_revocation_retries SET attempts = 0, first_started_at = ?, "
                "next_attempt_at = ?, paused = 0, lease_token = NULL, lease_expires_at = NULL, "
                "failure_kind = NULL, provider_not_before = NULL WHERE account_id = ?", (now, now, account_id),
            )
            return {"account_id": account_id, **revocation_status(connection, account_id)}
