import json
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone

from app.database import begin_immediate, connect_db
from app.security.token_cipher import TokenCipher
from app.repositories.revocation_retries import RevocationRetryBlocked, claim_revocation_retry, revocation_status

_PUBLIC_COLUMNS = (
    "id, platform, server_url, provider_account_id, username, "
    "connected_at, connection_status"
)


class AccountLifecycleConflict(RuntimeError):
    pass


@dataclass(frozen=True)
class AccountRevocation:
    account_id: int
    server_url: str
    provider_account_id: str
    encrypted_token: str = field(repr=False)
    attempt_token: str | None = field(default=None, repr=False)


def _token_context(server_url: str, provider_account_id: str) -> str:
    return json.dumps(
        ["mastodon", server_url, provider_account_id],
        separators=(",", ":"),
    )


def save_account(
    server_url: str,
    provider_account_id: str,
    username: str,
    token: str,
    *,
    cipher: TokenCipher,
) -> dict:
    # The OAuth service will supply a validated server origin and
    # account metadata obtained from the provider.
    if not all(
        isinstance(value, str) and value.strip()
        for value in (server_url, provider_account_id, username)
    ):
        raise ValueError("Account metadata must contain text.")

    encrypted = cipher.encrypt(
        token,
        _token_context(server_url, provider_account_id),
    )
    now = datetime.now(timezone.utc).isoformat()

    with connect_db() as connection:
        connection.row_factory = sqlite3.Row

        with connection:
            rows = connection.execute(
                f"""
                INSERT INTO connected_accounts (
                    platform, server_url, provider_account_id,
                    username, encrypted_token, connected_at
                )
                VALUES ('mastodon', ?, ?, ?, ?, ?)
                ON CONFLICT (platform, server_url, provider_account_id)
                DO UPDATE SET
                    username = excluded.username,
                    encrypted_token = excluded.encrypted_token,
                    connected_at = excluded.connected_at,
                    connection_status = 'active'
                WHERE connected_accounts.connection_status != 'revocation_pending'
                RETURNING {_PUBLIC_COLUMNS}
                """,
                (server_url, provider_account_id, username, encrypted, now),
            ).fetchall()
            if rows:
                connection.execute(
                    "DELETE FROM account_revocation_retries WHERE account_id = ?", (rows[0]["id"],),
                )

    if not rows:
        raise AccountLifecycleConflict(
            "Account revocation is in progress. Reconnect after it finishes."
        )

    return dict(rows[0])


def list_accounts(*, limit: int = 20, offset: int = 0) -> list[dict]:
    if not 1 <= limit <= 100 or offset < 0:
        raise ValueError("Invalid account pagination.")

    with connect_db() as connection:
        connection.row_factory = sqlite3.Row
        rows = connection.execute(
            f"""
            SELECT {_PUBLIC_COLUMNS}
            FROM connected_accounts
            ORDER BY id DESC
            LIMIT ? OFFSET ?
            """,
            (limit, offset),
        ).fetchall()
        result = [{**dict(row), **revocation_status(connection, row["id"])} for row in rows]

    return result


def load_account_token(account_id: int, *, cipher: TokenCipher) -> str:
    # Internal use by publishing services; never return this through an API.
    with connect_db() as connection:
        row = connection.execute(
            """
            SELECT server_url, provider_account_id, encrypted_token
            FROM connected_accounts
            WHERE id = ? AND connection_status = 'active'
            """,
            (account_id,),
        ).fetchone()

    if row is None:
        raise LookupError("Connected account not found.")

    server_url, provider_account_id, encrypted = row

    return cipher.decrypt(
        encrypted,
        _token_context(server_url, provider_account_id),
    )

def find_account(account_id: int) -> dict | None:
    with connect_db() as connection:
        connection.row_factory = sqlite3.Row
        row = connection.execute(
            f"""
            SELECT {_PUBLIC_COLUMNS}
            FROM connected_accounts
            WHERE id = ?
            """,
            (account_id,),
        ).fetchone()

    return dict(row) if row is not None else None


def begin_account_revocation(account_id: int) -> AccountRevocation | None:
    with connect_db() as connection:
        connection.row_factory = sqlite3.Row

        with connection:
            begin_immediate(connection)
            account = connection.execute(
                """
                SELECT server_url, provider_account_id,
                       encrypted_token, connection_status
                FROM connected_accounts
                WHERE id = ?
                """,
                (account_id,),
            ).fetchone()

            if account is None:
                raise LookupError("Connected account not found.")

            if account["connection_status"] == "revoked":
                return None

            try:
                attempt_token = claim_revocation_retry(connection, account_id, datetime.now(timezone.utc))
            except RevocationRetryBlocked as error:
                blocked = error
            else:
                connection.execute(
                    """
                    UPDATE connected_accounts
                    SET connection_status = 'revocation_pending'
                    WHERE id = ?
                    """,
                    (account_id,),
                )

                return AccountRevocation(
                    account_id=account_id,
                    server_url=account["server_url"],
                    provider_account_id=account["provider_account_id"],
                    encrypted_token=account["encrypted_token"],
                    attempt_token=attempt_token,
                )
        # The transaction owner persists a policy pause before reporting it.
        raise blocked


def decrypt_revocation_token(
    revocation: AccountRevocation,
    *,
    cipher: TokenCipher,
) -> str:
    # Internal use by the provider revocation service.
    return cipher.decrypt(
        revocation.encrypted_token,
        _token_context(
            revocation.server_url,
            revocation.provider_account_id,
        ),
    )


def finish_account_revocation(revocation: AccountRevocation) -> dict:
    with connect_db() as connection:
        connection.row_factory = sqlite3.Row

        with connection:
            begin_immediate(connection)
            rows = connection.execute(
                f"""
                UPDATE connected_accounts
                SET connection_status = 'revoked',
                    encrypted_token = ''
                WHERE id = ?
                  AND connection_status = 'revocation_pending'
                  AND encrypted_token = ?
                  AND EXISTS (
                      SELECT 1 FROM account_revocation_retries
                      WHERE account_id = connected_accounts.id AND lease_token = ?
                        AND lease_expires_at > ?
                  )
                RETURNING {_PUBLIC_COLUMNS}
                """,
                (revocation.account_id, revocation.encrypted_token, revocation.attempt_token,
                 datetime.now(timezone.utc).isoformat()),
            ).fetchall()

            if rows:
                now = datetime.now(timezone.utc).isoformat()
                connection.execute(
                    "UPDATE account_revocation_retries SET lease_token = NULL, lease_expires_at = NULL, "
                    "next_attempt_at = NULL, paused = 0, failure_kind = NULL WHERE account_id = ?",
                    (revocation.account_id,),
                )
                connection.execute(
                    "UPDATE account_revocation_attempts SET outcome = 'success', finished_at = ? "
                    "WHERE lease_token = ?", (now, revocation.attempt_token),
                )
                return dict(rows[0])

            account = connection.execute(
                f"""
                SELECT {_PUBLIC_COLUMNS}
                FROM connected_accounts
                WHERE id = ?
                """,
                (revocation.account_id,),
            ).fetchone()

            if account is None:
                raise LookupError("Connected account not found.")

            if account["connection_status"] == "revoked":
                return dict(account)

            raise AccountLifecycleConflict(
                "Account credentials changed during revocation. Refresh its status."
            )
