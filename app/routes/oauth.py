import sqlite3
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import RedirectResponse, JSONResponse

from app.config import load_mastodon_oauth_settings, load_token_cipher
from app.repositories.accounts import AccountLifecycleConflict
from app.publishers.errors import ConfigurationError
from app.repositories.oauth_flows import FLOW_TTL_SECONDS, OAuthStateError
from app.security.oauth import callback_origin
from app.services.oauth import begin_oauth, complete_oauth, OAuthConnectionError

router = APIRouter(prefix="/oauth/mastodon", tags=["oauth"])
OAUTH_COOKIE = "studio_oauth_binding"


@router.post("/start")
def start_connection(request: Request):
    try:
        settings = load_mastodon_oauth_settings()
    except ConfigurationError:
        raise HTTPException(
            status_code=503,
            detail="Mastodon OAuth is not configured.",
        ) from None

    if request.headers.get("origin") != callback_origin(settings.redirect_uri):
        raise HTTPException(
            status_code=403,
            detail="Start the connection from the configured dashboard origin.",
        )

    try:
        started = begin_oauth(settings, cipher=load_token_cipher())
    except ConfigurationError:
        raise HTTPException(
            status_code=503,
            detail="OAuth encryption is not configured.",
        ) from None
    except (sqlite3.Error, OSError):
        raise HTTPException(
            status_code=503,
            detail="Could not start the connection. Try again.",
        ) from None

    response = RedirectResponse(
        started.authorization_url,
        status_code=303,
        headers={
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
        },
    )
    response.set_cookie(
        OAUTH_COOKIE,
        started.browser_binding,
        max_age=FLOW_TTL_SECONDS,
        path="/oauth/mastodon",
        httponly=True,
        secure=urlsplit(settings.redirect_uri).scheme == "https",
        samesite="lax",
    )
    return response

def _callback_response(response, *, clear_cookie=False, secure=False):
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"

    if clear_cookie:
        response.delete_cookie(
            OAUTH_COOKIE,
            path="/oauth/mastodon",
            httponly=True,
            secure=secure,
            samesite="lax",
        )

    return response


@router.get("/callback")
def finish_connection(request: Request):
    parameters = request.query_params

    if (
        len(parameters.getlist("state")) != 1
        or len(parameters.getlist("code")) > 1
        or len(parameters.getlist("error")) > 1
        or ("code" in parameters and "error" in parameters)
    ):
        return _callback_response(JSONResponse(
            status_code=400,
            content={"detail": "Invalid OAuth callback. Start again."},
        ))

    try:
        settings = load_mastodon_oauth_settings()
        cipher = load_token_cipher()
    except ConfigurationError:
        return _callback_response(JSONResponse(
            status_code=503,
            content={"detail": "OAuth configuration is unavailable."},
        ))

    secure = urlsplit(settings.redirect_uri).scheme == "https"

    try:
        complete_oauth(
            parameters["state"],
            request.cookies.get(OAUTH_COOKIE, ""),
            parameters.get("code"),
            settings,
            cipher=cipher,
            provider_error=parameters.get("error"),
        )
    except OAuthStateError:
        return _callback_response(JSONResponse(
            status_code=400,
            content={
                "detail": "OAuth connection is invalid or expired. Start again."
            },
        ))
    except OAuthConnectionError as error:
        return _callback_response(
            JSONResponse(
                status_code=error.status_code,
                content={"detail": str(error)},
            ),
            clear_cookie=True,
            secure=secure,
        )
    except AccountLifecycleConflict:
        return _callback_response(
            JSONResponse(
                status_code=409,
                content={
                    "detail": "Account revocation is in progress. "
                              "Reconnect after it finishes."
                },
            ),
            clear_cookie=True,
            secure=secure,
        )
    except (sqlite3.Error, OSError):
        return _callback_response(
            JSONResponse(
                status_code=503,
                content={"detail": "Could not save the connection. Start again."},
            ),
            clear_cookie=True,
            secure=secure,
        )

    return _callback_response(
        RedirectResponse("/dashboard?mastodon=connected", status_code=303),
        clear_cookie=True,
        secure=secure,
    )
