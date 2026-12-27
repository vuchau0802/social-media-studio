import httpx
from app.repositories.revocation_retries import fail_revocation
from app.publishers.retry import retry_delay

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
        fail_revocation(revocation, failure_kind="configuration", permanent=True)
        raise AccountRevocationError(
            "Could not load revocation credentials. Account remains disabled. "
            "Check OAuth and encryption settings, then explicitly resume revocation.",
            status_code=503,
        ) from None

    try:
        with httpx.Client(
            timeout=10,
            follow_redirects=False,
            trust_env=False,
            transport=transport,
        ) as client:
            with client.stream(
                "POST",
                f"{revocation.server_url}/oauth/revoke",
                data={
                    "client_id": settings.client_id,
                    "client_secret": settings.client_secret,
                    "token": token,
                },
            ) as response:
                status = response.status_code
                provider_delay = retry_delay(response.headers) if status == 429 else 30
    except httpx.TimeoutException:
        fail_revocation(revocation, failure_kind="infrastructure")
        raise AccountRevocationError(
            "Mastodon revocation timed out. Account remains disabled. "
            "Retry to confirm revocation.",
            status_code=504,
        ) from None
    except httpx.RequestError:
        fail_revocation(revocation, failure_kind="infrastructure")
        raise AccountRevocationError(
            "Could not confirm Mastodon revocation. "
            "Account remains disabled. Retry revocation."
        ) from None

    if status != 200:
        fail_revocation(
            revocation, failure_kind="rate_limited" if status == 429 else "provider_rejection",
            permanent=status < 500 and status != 429, delay=provider_delay,
        )
        raise AccountRevocationError(
            f"Mastodon revocation returned HTTP {status}. "
            "Account remains disabled. Check its retry status after resolving the provider error."
        )

    return finish_account_revocation(revocation)
