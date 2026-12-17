import httpx

from app.config import load_mastodon_oauth_settings, load_token_cipher
from app.repositories.accounts import (
    AccountLifecycleConflict,
    begin_account_revocation,
    decrypt_revocation_token,
    find_account,
    finish_account_revocation,
)


class AccountRevocationError(RuntimeError):
    def __init__(self, message: str, *, status_code: int = 502):
        super().__init__(message)
        self.status_code = status_code


def revoke_connected_account(
    account_id: int,
    *,
    transport: httpx.BaseTransport | None = None,
) -> dict:
    revocation = begin_account_revocation(account_id)

    if revocation is None:
        account = find_account(account_id)

        if account is None:
            raise LookupError("Connected account not found.")

        if account["connection_status"] != "revoked":
            raise AccountLifecycleConflict(
                "Account changed during revocation. Refresh its status."
            )

        return account

    try:
        settings = load_mastodon_oauth_settings()

        if settings.base_url != revocation.server_url:
            raise ValueError("OAuth server mismatch.")

        token = decrypt_revocation_token(
            revocation,
            cipher=load_token_cipher(),
        )
    except (ValueError, OSError):
        raise AccountRevocationError(
            "Could not load revocation credentials. Account remains disabled. "
            "Check OAuth and encryption settings, then retry.",
            status_code=503,
        ) from None

    try:
        with httpx.Client(
            timeout=10,
            follow_redirects=False,
            trust_env=False,
            transport=transport,
        ) as client:
            response = client.post(
                f"{revocation.server_url}/oauth/revoke",
                data={
                    "client_id": settings.client_id,
                    "client_secret": settings.client_secret,
                    "token": token,
                },
            )
    except httpx.TimeoutException:
        raise AccountRevocationError(
            "Mastodon revocation timed out. Account remains disabled. "
            "Retry to confirm revocation.",
            status_code=504,
        ) from None
    except httpx.RequestError:
        raise AccountRevocationError(
            "Could not confirm Mastodon revocation. "
            "Account remains disabled. Retry revocation."
        ) from None

    if response.status_code != 200:
        raise AccountRevocationError(
            f"Mastodon revocation returned HTTP {response.status_code}. "
            "Account remains disabled. Retry after resolving the provider error."
        )

    return finish_account_revocation(revocation)