import base64
import binascii
import secrets
from ipaddress import ip_address
from urllib.parse import urlsplit

from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from app.config import OperatorSettings, load_operator_settings
from app.publishers.errors import ConfigurationError
from app.security.auth_throttle import AuthFailureThrottle


def _valid_credentials(authorizations: list[str], settings: OperatorSettings) -> bool:
    if len(authorizations) == 1 and len(authorizations[0]) <= 8192:
        try:
            scheme, encoded = authorizations[0].split(" ", 1)
            if scheme.lower() == "basic":
                decoded = base64.b64decode(encoded, validate=True).decode("utf-8")
                username, password = decoded.split(":", 1)
                user_matches = secrets.compare_digest(username.encode(), settings.username.encode())
                password_matches = secrets.compare_digest(password.encode(), settings.password.encode())
                return user_matches and password_matches
        except (ValueError, UnicodeError, binascii.Error):
            pass
    return False


def _client_key(scope: Scope) -> str:
    # Forwarding headers are deliberately not consulted here.
    client = scope.get("client")
    try:
        address = ip_address(client[0]) if client else None
        if address is not None:
            # Normalize IPv4-mapped IPv6 peers into the same bucket as IPv4.
            mapped = getattr(address, "ipv4_mapped", None)
            return str(mapped or address)
    except ValueError:
        pass
    return "unknown"


def _origin(value: str):
    try:
        parsed = urlsplit(value)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path not in {"", "/"}
            or parsed.query or parsed.fragment
        ):
            return None
        return (parsed.scheme, parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80))
    except ValueError:
        return None


class OperatorAuthMiddleware:
    PUBLIC_HEALTH = frozenset({"/health", "/ready", "/worker-health"})

    def __init__(
        self, app: ASGIApp, settings: OperatorSettings | None = None,
        throttle: AuthFailureThrottle | None = None,
    ):
        self.app = app
        self.settings = settings
        self.throttle = throttle if throttle is not None else AuthFailureThrottle()

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        if scope["method"] in {"GET", "HEAD"} and scope["path"] in self.PUBLIC_HEALTH:
            async def public_response(message):
                if message["type"] == "http.response.start":
                    MutableHeaders(scope=message)["Cache-Control"] = "no-store"
                await send(message)
            await self.app(scope, receive, public_response)
            return

        try:
            settings = self.settings or load_operator_settings()
        except (ConfigurationError, OSError, UnicodeError):
            await JSONResponse(
                {"detail": "Operator authentication is not configured."},
                status_code=503, headers={"Cache-Control": "no-store"},
            )(scope, receive, send)
            return

        headers = Headers(scope=scope)
        authorizations = headers.getlist("authorization")
        valid, retry_after = self.throttle.authenticate(
            _client_key(scope),
            lambda: _valid_credentials(authorizations, settings),
            count_failure=bool(authorizations),
        )
        if retry_after is not None:
            await JSONResponse(
                {"detail": "Too many authentication failures. Try again later."},
                status_code=429,
                headers={"Retry-After": str(retry_after), "Cache-Control": "no-store"},
            )(scope, receive, send)
            return
        if not valid:
            await JSONResponse(
                {"detail": "Operator authentication required."}, status_code=401,
                headers={
                    "WWW-Authenticate": 'Basic realm="Social Media Studio", charset="UTF-8"',
                    "Cache-Control": "no-store",
                },
            )(scope, receive, send)
            return

        if scope["method"] not in {"GET", "HEAD", "OPTIONS"}:
            origins = headers.getlist("origin")
            expected = _origin(f"{scope['scheme']}://{headers.get('host', '')}")
            if (
                headers.get("sec-fetch-site") == "cross-site"
                or len(origins) > 1
                or (origins and (_origin(origins[0]) is None or _origin(origins[0]) != expected))
            ):
                await JSONResponse(
                    {"detail": "Cross-origin writes are not allowed."}, status_code=403,
                    headers={"Cache-Control": "no-store"},
                )(scope, receive, send)
                return

        async def private_response(message):
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message)["Cache-Control"] = "no-store"
            await send(message)

        await self.app(scope, receive, private_response)
