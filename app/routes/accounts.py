import sqlite3

from fastapi import APIRouter, HTTPException, Path, Query, Request
from fastapi.responses import JSONResponse

from app.config import load_mastodon_oauth_settings
from app.publishers.errors import ConfigurationError
from app.repositories.accounts import AccountLifecycleConflict, list_accounts
from app.repositories.revocation_retries import RevocationRetryBlocked, resume_account_revocation
from app.security.oauth import callback_origin
from app.services.account_revocation import (
    AccountRevocationError,
    revoke_connected_account,
)

router = APIRouter(prefix="/accounts", tags=["accounts"])


@router.get("")
def get_accounts(
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
):
    return list_accounts(limit=limit, offset=offset)


def _disconnect_error(status_code: int, detail: str, retry_after: int | None = None) -> HTTPException:
    headers = {"Cache-Control": "no-store"}
    if retry_after is not None:
        headers["Retry-After"] = str(max(1, retry_after))
    return HTTPException(
        status_code=status_code,
        detail=detail,
        headers=headers,
    )


@router.post("/{account_id}/disconnect")
def disconnect_account(
    request: Request,
    account_id: int = Path(gt=0),
):
    try:
        settings = load_mastodon_oauth_settings()
    except ConfigurationError:
        raise _disconnect_error(
            503,
            "OAuth configuration is unavailable.",
        ) from None

    if request.headers.get("origin") != callback_origin(settings.redirect_uri):
        raise _disconnect_error(
            403,
            "Disconnect from the configured dashboard origin.",
        )

    try:
        account = revoke_connected_account(account_id)
    except LookupError:
        raise _disconnect_error(
            404,
            "Connected account not found.",
        ) from None
    except AccountLifecycleConflict:
        raise _disconnect_error(
            409,
            "Account changed during revocation. Refresh its status.",
        ) from None
    except RevocationRetryBlocked as error:
        raise _disconnect_error(error.status_code, str(error), error.retry_after) from None
    except AccountRevocationError as error:
        raise _disconnect_error(error.status_code, str(error)) from None
    except (sqlite3.Error, OSError):
        raise _disconnect_error(
            503,
            "Could not confirm disconnection. Refresh account status before retrying.",
        ) from None

    return JSONResponse(
        content=account,
        headers={"Cache-Control": "no-store"},
    )


@router.post("/{account_id}/revocation/resume")
def resume_revocation(request: Request, account_id: int = Path(gt=0)):
    try:
        settings = load_mastodon_oauth_settings()
    except ConfigurationError:
        raise _disconnect_error(503, "OAuth configuration is unavailable.") from None
    if request.headers.get("origin") != callback_origin(settings.redirect_uri):
        raise _disconnect_error(403, "Resume revocation from the configured dashboard origin.")
    try:
        result = resume_account_revocation(account_id)
    except LookupError as error:
        raise _disconnect_error(404, str(error)) from None
    except RevocationRetryBlocked as error:
        raise _disconnect_error(error.status_code, str(error), error.retry_after) from None
    return JSONResponse(content=result, headers={"Cache-Control": "no-store"})
