import base64
import hashlib
import re
import secrets
from dataclasses import dataclass, field
from urllib.parse import urlsplit


def pkce_challenge(verifier: str) -> str:
    if (
        not isinstance(verifier, str)
        or re.fullmatch(r"[A-Za-z0-9._~-]{43,128}", verifier) is None
    ):
        raise ValueError("Invalid PKCE verifier.")

    digest = hashlib.sha256(verifier.encode("ascii")).digest()

    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


@dataclass(frozen=True)
class OAuthSecrets:
    state: str = field(repr=False)
    browser_binding: str = field(repr=False)
    code_verifier: str = field(repr=False)

    @property
    def code_challenge(self) -> str:
        return pkce_challenge(self.code_verifier)


def create_oauth_secrets() -> OAuthSecrets:
    return OAuthSecrets(
        state=secrets.token_urlsafe(32),
        browser_binding=secrets.token_urlsafe(32),
        code_verifier=secrets.token_urlsafe(32),
    )


def callback_origin(redirect_uri: str) -> str:
    parsed = urlsplit(redirect_uri)
    host = parsed.hostname

    if not host:
        raise ValueError("Invalid callback origin.")

    if ":" in host:
        host = f"[{host}]"

    port = parsed.port
    default_port = 443 if parsed.scheme == "https" else 80
    authority = f"{host}:{port}" if port and port != default_port else host
    return f"{parsed.scheme}://{authority}"
