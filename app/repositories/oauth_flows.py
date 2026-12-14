import hashlib
import json
import re
import time

from app.config import MastodonOAuthSettings
from app.database import begin_immediate, connect_db
from app.security.oauth import OAuthSecrets
from app.security.token_cipher import TokenCipher

FLOW_TTL_SECONDS = 600


class OAuthStateError(ValueError):
    pass


def _invalid_flow() -> OAuthStateError:
    return OAuthStateError(
        "OAuth connection is invalid or expired. Start again."
    )


def _digest(value: str) -> str:
    if (
        not isinstance(value, str)
        or re.fullmatch(r"[A-Za-z0-9_-]{43}", value) is None
    ):
        raise _invalid_flow()

    return hashlib.sha256(value.encode("ascii")).hexdigest()


def _context(
    state_hash: str,
    browser_hash: str,
    settings: MastodonOAuthSettings,
    expires_at: float,
) -> str:
    return json.dumps(
        [
            "mastodon-oauth",
            state_hash,
            browser_hash,
            settings.base_url,
            settings.client_id,
            settings.redirect_uri,
            expires_at,
        ],
        separators=(",", ":"),
    )


def save_oauth_flow(
    flow: OAuthSecrets,
    settings: MastodonOAuthSettings,
    *,
    cipher: TokenCipher,
) -> None:
    state_hash = _digest(flow.state)
    browser_hash = _digest(flow.browser_binding)
    now = time.time()
    expires_at = now + FLOW_TTL_SECONDS

    encrypted = cipher.encrypt(
        flow.code_verifier,
        _context(state_hash, browser_hash, settings, expires_at),
    )

    with connect_db() as connection:
        with connection:
            begin_immediate(connection)
            connection.execute(
                "DELETE FROM oauth_flows WHERE expires_at <= ?",
                (now,),
            )
            connection.execute(
                """
                INSERT INTO oauth_flows (
                    state_hash, browser_hash, encrypted_verifier,
                    server_url, client_id, redirect_uri, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    state_hash,
                    browser_hash,
                    encrypted,
                    settings.base_url,
                    settings.client_id,
                    settings.redirect_uri,
                    expires_at,
                ),
            )


def consume_oauth_flow(
    state: str,
    browser_binding: str,
    settings: MastodonOAuthSettings,
    *,
    cipher: TokenCipher,
) -> str:
    state_hash = _digest(state)
    browser_hash = _digest(browser_binding)

    with connect_db() as connection:
        with connection:
            begin_immediate(connection)

            rows = connection.execute(
                """
                DELETE FROM oauth_flows
                WHERE state_hash = ?
                  AND browser_hash = ?
                  AND server_url = ?
                  AND client_id = ?
                  AND redirect_uri = ?
                  AND expires_at > ?
                RETURNING encrypted_verifier, expires_at
                """,
                (
                    state_hash,
                    browser_hash,
                    settings.base_url,
                    settings.client_id,
                    settings.redirect_uri,
                    time.time(),
                ),
            ).fetchall()

            if not rows:
                raise _invalid_flow()

            encrypted, expires_at = rows[0]

            try:
                return cipher.decrypt(
                    encrypted,
                    _context(state_hash, browser_hash, settings, expires_at),
                )
            except ValueError:
                raise _invalid_flow() from None