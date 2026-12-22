import httpx
from dataclasses import dataclass, field
from urllib.parse import urlencode

from app.config import MastodonOAuthSettings
from app.repositories.oauth_flows import save_oauth_flow, consume_oauth_flow
from app.security.oauth import create_oauth_secrets
from app.security.token_cipher import TokenCipher
from app.repositories.accounts import save_account

@dataclass(frozen=True)
class OAuthStart:
    authorization_url: str = field(repr=False)
    browser_binding: str = field(repr=False)


def begin_oauth(
    settings: MastodonOAuthSettings,
    *,
    cipher: TokenCipher,
) -> OAuthStart:
    flow = create_oauth_secrets()
    save_oauth_flow(flow, settings, cipher=cipher)

    parameters = urlencode({
        "response_type": "code",
        "client_id": settings.client_id,
        "redirect_uri": settings.redirect_uri,
        "scope": "read:accounts read:statuses write:statuses",
        "state": flow.state,
        "code_challenge": flow.code_challenge,
        "code_challenge_method": "S256",
    })

    return OAuthStart(
        authorization_url=f"{settings.base_url}/oauth/authorize?{parameters}",
        browser_binding=flow.browser_binding,
    )

class OAuthConnectionError(RuntimeError):
    def __init__(self, message: str, *, status_code: int = 502):
        super().__init__(message)
        self.status_code = status_code


def _response_object(response: httpx.Response, operation: str) -> dict:
    if response.status_code != 200:
        raise OAuthConnectionError(
            f"Mastodon {operation} failed with HTTP {response.status_code}. "
            "Start the connection again."
        )

    try:
        payload = response.json()
    except ValueError:
        raise OAuthConnectionError(
            "Mastodon returned an invalid response. Start again."
        ) from None

    if not isinstance(payload, dict):
        raise OAuthConnectionError(
            "Mastodon returned an invalid response. Start again."
        )

    return payload


def complete_oauth(
    state: str,
    browser_binding: str,
    code: str | None,
    settings: MastodonOAuthSettings,
    *,
    cipher: TokenCipher,
    provider_error: str | None = None,
    transport: httpx.BaseTransport | None = None,
) -> dict:
    verifier = consume_oauth_flow(
        state,
        browser_binding,
        settings,
        cipher=cipher,
    )

    if provider_error is not None:
        raise OAuthConnectionError(
            "Authorization was not completed. Start the connection again.",
            status_code=400,
        )

    if not isinstance(code, str) or not code.strip() or len(code) > 4096:
        raise OAuthConnectionError(
            "Authorization code is missing or invalid. Start again.",
            status_code=400,
        )

    try:
        with httpx.Client(
            timeout=10,
            follow_redirects=False,
            trust_env=False,
            transport=transport,
        ) as client:
            token_response = client.post(
                f"{settings.base_url}/oauth/token",
                data={
                    "grant_type": "authorization_code",
                    "client_id": settings.client_id,
                    "client_secret": settings.client_secret,
                    "redirect_uri": settings.redirect_uri,
                    "code": code,
                    "code_verifier": verifier,
                },
            )
            token_data = _response_object(token_response, "token exchange")

            token = token_data.get("access_token")
            token_type = token_data.get("token_type")
            scope = token_data.get("scope")

            if (
                not isinstance(token, str)
                or not token
                or any(character.isspace() for character in token)
                or not isinstance(token_type, str)
                or token_type.lower() != "bearer"
                or not isinstance(scope, str)
            ):
                raise OAuthConnectionError(
                    "Mastodon returned invalid token details. Start again."
                )

            granted = set(scope.split())
            if not all(
                required in granted or required.split(":")[0] in granted
                for required in ("read:accounts", "read:statuses", "write:statuses")
            ):
                raise OAuthConnectionError(
                    "Required permissions were not granted. Start again."
                )

            account_response = client.get(
                f"{settings.base_url}/api/v1/accounts/verify_credentials",
                headers={"Authorization": f"Bearer {token}"},
            )
            account = _response_object(account_response, "account verification")
    except httpx.RequestError:
        raise OAuthConnectionError(
            "Could not contact Mastodon. Start the connection again."
        ) from None

    provider_id = account.get("id")
    username = account.get("acct") or account.get("username")

    if (
        not isinstance(provider_id, str)
        or not provider_id.strip()
        or not isinstance(username, str)
        or not username.strip()
    ):
        raise OAuthConnectionError(
            "Mastodon returned invalid account details. Start again."
        )

    return save_account(
        settings.base_url,
        provider_id,
        username,
        token,
        cipher=cipher,
    )
