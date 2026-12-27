import os
import base64
import binascii
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import dotenv_values
from app.publishers.errors import ConfigurationError
from app.security.token_cipher import TokenCipher
ENV_PATH = Path(__file__).resolve().parent.parent / ".env"


@dataclass(frozen=True)
class OperatorSettings:
    username: str
    password: str = field(repr=False)

    def __post_init__(self):
        if (
            not 1 <= len(self.username) <= 64
            or ":" in self.username
            or any(ord(character) < 32 or ord(character) == 127 for character in self.username)
            or not self.username.strip()
            or not 12 <= len(self.password) <= 256
            or any(ord(character) < 32 or ord(character) == 127 for character in self.password)
        ):
            raise ConfigurationError("Valid operator credentials are required (password: 12–256 characters).")


def load_operator_settings() -> OperatorSettings:
    values = {**dotenv_values(ENV_PATH, interpolate=False), **os.environ}
    return OperatorSettings(
        username=(values.get("STUDIO_OPERATOR_USERNAME") or "").strip(),
        password=values.get("STUDIO_OPERATOR_PASSWORD") or "",
    )


def load_generation_budget_micro_usd() -> int:
    values = {**dotenv_values(ENV_PATH), **os.environ}
    raw = (values.get("GENERATION_BUDGET_MICRO_USD") or "0").strip()
    if not raw.isascii() or not raw.isdigit() or len(raw) > 12:
        raise ConfigurationError(
            "GENERATION_BUDGET_MICRO_USD must be a non-negative integer of at most 12 digits."
        )
    return int(raw)


@dataclass(frozen=True)
class MastodonSettings:
    base_url: str
    access_token: str = field(repr=False)


def load_mastodon_settings() -> MastodonSettings:
    values = {
        **dotenv_values(ENV_PATH),
        **os.environ,
    }

    base_url = (values.get("MASTODON_BASE_URL") or "").strip().rstrip("/")
    access_token = (values.get("MASTODON_ACCESS_TOKEN") or "").strip()

    if not base_url or not access_token:
        raise ConfigurationError(
            "MASTODON_BASE_URL and MASTODON_ACCESS_TOKEN are required."
        )

    if access_token.lower() in {
        "replace_with_mastodon_access_token", "replace_with_your_access_token",
        "your_actual_access_token", "paste_your_actual_token_here",
    }:
        raise ConfigurationError("Replace the placeholder Mastodon access token.")

    parsed = urlsplit(base_url)

    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path
        or parsed.query
        or parsed.fragment
    ):
        raise ConfigurationError(
            "MASTODON_BASE_URL must be an HTTPS server origin."
        )

    return MastodonSettings(
        base_url=base_url,
        access_token=access_token,
    )

def resolve_publisher(platform: str) -> str:
    supported = {"mock_x", "mock_linkedin", "mastodon"}

    if platform not in supported:
        raise ConfigurationError("Unknown platform.")

    values = {
        **dotenv_values(ENV_PATH),
        **os.environ,
    }

    variable = f"PUBLISHER_{platform.upper()}"
    adapter = (values.get(variable) or platform).strip()

    if adapter not in supported:
        raise ConfigurationError(
            f"{variable} must be mock_x, mock_linkedin, or mastodon."
        )

    return adapter

def load_token_cipher() -> TokenCipher:
    values = {
        **dotenv_values(ENV_PATH),
        **os.environ,
    }
    encoded = (values.get("STUDIO_TOKEN_ENCRYPTION_KEY") or "").strip()

    if not encoded:
        raise ConfigurationError(
            "STUDIO_TOKEN_ENCRYPTION_KEY is required for encrypted account storage."
        )

    try:
        key = base64.b64decode(
            encoded.encode("ascii"),
            altchars=b"-_",
            validate=True,
        )

        if (
            len(key) != 32
            or base64.urlsafe_b64encode(key).decode("ascii") != encoded
        ):
            raise ValueError("Invalid key format.")
    except (binascii.Error, ValueError, UnicodeError):
        raise ConfigurationError(
            "STUDIO_TOKEN_ENCRYPTION_KEY must be URL-safe Base64 for a 32-byte key."
        ) from None

    return TokenCipher(key)

@dataclass(frozen=True)
class MastodonOAuthSettings:
    base_url: str
    client_id: str
    client_secret: str = field(repr=False)
    redirect_uri: str


def load_mastodon_oauth_settings() -> MastodonOAuthSettings:
    values = {
        **dotenv_values(ENV_PATH),
        **os.environ,
    }

    names = (
        "MASTODON_BASE_URL",
        "MASTODON_CLIENT_ID",
        "MASTODON_CLIENT_SECRET",
        "MASTODON_REDIRECT_URI",
    )
    settings = {
        name: (values.get(name) or "").strip()
        for name in names
    }

    if not all(settings.values()):
        raise ConfigurationError(
            "Mastodon OAuth requires the server URL, client ID, "
            "client secret, and redirect URI."
        )

    base_url = settings["MASTODON_BASE_URL"].rstrip("/")
    redirect_uri = settings["MASTODON_REDIRECT_URI"]

    try:
        server = urlsplit(base_url)
        callback = urlsplit(redirect_uri)

        valid_server = (
            server.scheme == "https"
            and bool(server.hostname)
            and server.port != 0
            and server.username is None
            and server.password is None
            and not server.path
            and not server.query
            and not server.fragment
            and not any(character.isspace() for character in base_url)
            and "\\" not in base_url
        )

        valid_callback = (
            bool(callback.hostname)
            and callback.port != 0
            and (
                callback.scheme == "https"
                or (
                    callback.scheme == "http"
                    and callback.hostname in {"127.0.0.1", "localhost", "::1"}
                )
            )
            and callback.username is None
            and callback.password is None
            and callback.path == "/oauth/mastodon/callback"
            and not callback.query
            and not callback.fragment
            and not any(character.isspace() for character in redirect_uri)
            and "\\" not in redirect_uri
        )
    except ValueError:
        raise ConfigurationError("Invalid Mastodon OAuth URL configuration.") from None

    if not valid_server:
        raise ConfigurationError(
            "OAuth Mastodon server must be an HTTPS origin."
        )

    if not valid_callback:
        raise ConfigurationError(
            "OAuth callback must use HTTPS or local HTTP "
            "and the /oauth/mastodon/callback path."
        )

    return MastodonOAuthSettings(
        base_url=base_url,
        client_id=settings["MASTODON_CLIENT_ID"],
        client_secret=settings["MASTODON_CLIENT_SECRET"],
        redirect_uri=redirect_uri,
    )

@dataclass(frozen=True)
class GeminiSettings:
    api_key: str = field(repr=False)
    model: str


def load_gemini_settings() -> GeminiSettings:
    values = {**dotenv_values(ENV_PATH), **os.environ}

    api_key = (values.get("GEMINI_API_KEY") or "").strip()
    model = (values.get("GEMINI_MODEL") or "").strip()

    if not api_key or api_key.lower() in {
        "your_key_here",
        "replace_with_gemini_api_key",
    }:
        raise ConfigurationError("A valid GEMINI_API_KEY is required.")

    if not model or any(
        character not in
        "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-._"
        for character in model
    ):
        raise ConfigurationError("A valid GEMINI_MODEL is required.")

    return GeminiSettings(api_key=api_key, model=model)

def load_caption_generator_name() -> str:
    values = {**dotenv_values(ENV_PATH), **os.environ}
    name = (values.get("CAPTION_GENERATOR") or "template").strip()

    if name not in {"template", "gemini"}:
        raise ConfigurationError(
            "CAPTION_GENERATOR must be template or gemini."
        )

    return name

def load_generation_max_ai_attempts() -> int:
    values = {**dotenv_values(ENV_PATH), **os.environ}
    raw = (
        values.get("GENERATION_MAX_AI_ATTEMPTS_PER_ARTICLE")
        or "10"
    ).strip()

    if (
        not raw.isascii()
        or not raw.isdigit()
        or len(raw) > 4
        or not 1 <= int(raw) <= 1000
    ):
        raise ConfigurationError(
            "GENERATION_MAX_AI_ATTEMPTS_PER_ARTICLE "
            "must be an integer from 1 to 1000."
        )

    return int(raw)

@dataclass(frozen=True)
class GeminiBillingSettings:
    mode: str
    request_reservation_micro_usd: int
    pricing_model: str | None = None
    input_rate_micro_usd_per_million: int | None = None
    cached_input_rate_micro_usd_per_million: int | None = None
    output_rate_micro_usd_per_million: int | None = None


def load_gemini_billing_settings() -> GeminiBillingSettings:
    values = {**dotenv_values(ENV_PATH), **os.environ}

    mode = (values.get("GEMINI_BILLING_MODE") or "").strip()
    raw = (
        values.get("GEMINI_REQUEST_RESERVATION_MICRO_USD") or ""
    ).strip()

    if mode not in {"free", "paid"}:
        raise ConfigurationError(
            "Declare GEMINI_BILLING_MODE as free or paid."
        )

    if (
        not raw.isascii()
        or not raw.isdigit()
        or len(raw) > 12
    ):
        raise ConfigurationError(
            "Gemini request reservation must be a non-negative "
            "integer of at most 12 digits."
        )

    reservation = int(raw)

    if mode == "free" and reservation != 0:
        raise ConfigurationError(
            "Free mode requires a zero reservation."
        )

    if mode == "paid" and reservation == 0:
        raise ConfigurationError(
            "Paid mode requires a positive request reservation."
        )

    if mode == "free":
        return GeminiBillingSettings(mode, reservation)

    pricing_model = (values.get("GEMINI_PRICING_MODEL") or "").strip()
    if not pricing_model or pricing_model != (values.get("GEMINI_MODEL") or "").strip():
        raise ConfigurationError("Paid Gemini pricing must match the configured model.")

    rates = []
    for name in (
        "GEMINI_INPUT_RATE_MICRO_USD_PER_MILLION",
        "GEMINI_CACHED_INPUT_RATE_MICRO_USD_PER_MILLION",
        "GEMINI_OUTPUT_RATE_MICRO_USD_PER_MILLION",
    ):
        value = (values.get(name) or "").strip()
        if not value.isascii() or not value.isdigit() or len(value) > 12:
            raise ConfigurationError("Paid Gemini requires explicit non-negative token rates.")
        rates.append(int(value))
    return GeminiBillingSettings(mode, reservation, pricing_model, *rates)
