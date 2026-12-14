import json
import sqlite3
from datetime import datetime, timezone

from app.database import connect_db
from app.security.token_cipher import TokenCipher

_PUBLIC_COLUMNS = (
    "id, platform, server_url, provider_account_id, username, connected_at"
)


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
                    connected_at = excluded.connected_at
                RETURNING {_PUBLIC_COLUMNS}
                """,
                (server_url, provider_account_id, username, encrypted, now),
            ).fetchall()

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

    return [dict(row) for row in rows]


def load_account_token(account_id: int, *, cipher: TokenCipher) -> str:
    # Internal use by publishing services; never return this through an API.
    with connect_db() as connection:
        row = connection.execute(
            """
            SELECT server_url, provider_account_id, encrypted_token
            FROM connected_accounts
            WHERE id = ?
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