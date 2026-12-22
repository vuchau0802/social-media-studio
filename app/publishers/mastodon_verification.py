import json
import unicodedata
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import urlsplit

import httpx


class PublicationVerificationError(RuntimeError):
    def __init__(self, message: str, status_code: int = 409):
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True)
class MastodonPublication:
    post_id: str
    url: str
    account_id: str
    created_at: datetime


def _url(value: str) -> tuple:
    try:
        parsed = urlsplit(value)
        if (
            parsed.scheme != "https" or not parsed.hostname
            or parsed.username is not None or parsed.password is not None
            or parsed.query or parsed.fragment or "\\" in value
            or any(character.isspace() for character in value)
        ):
            raise ValueError
        return ("https", parsed.hostname.lower(), parsed.port or 443, parsed.path or "/")
    except (ValueError, TypeError, AttributeError):
        raise PublicationVerificationError("Publication URL must match the configured HTTPS Mastodon server.") from None


def _text(value: str) -> str:
    return unicodedata.normalize("NFC", value.replace("\r\n", "\n")).strip()


def _get(client: httpx.Client, url: str, token: str) -> dict:
    with client.stream("GET", url, headers={"Authorization": f"Bearer {token}"}) as response:
        if response.status_code in {401, 403}:
            raise PublicationVerificationError(
                "Mastodon verification requires valid credentials and read:statuses permission. Reconnect the account.", 503,
            )
        if response.status_code == 429:
            raise PublicationVerificationError("Mastodon verification is rate limited. Try again later.", 429)
        if response.status_code != 200:
            raise PublicationVerificationError(
                f"Publication evidence could not be verified (HTTP {response.status_code}).",
                503 if response.status_code >= 500 else 409,
            )
        body = bytearray()
        for chunk in response.iter_bytes():
            body.extend(chunk)
            if len(body) > 262144:
                raise PublicationVerificationError("Mastodon verification response exceeded its size limit.", 502)
    try:
        data = json.loads(body)
        if not isinstance(data, dict):
            raise ValueError
        return data
    except (ValueError, TypeError):
        raise PublicationVerificationError("Mastodon returned invalid verification data.", 502) from None


def verify_mastodon_publication(
    base_url: str, token: str, post_id: str, url: str, expected_text: str,
    *, expected_account_id: str | None = None,
    transport: httpx.BaseTransport | None = None,
) -> MastodonPublication:
    if not isinstance(post_id, str) or not post_id.isascii() or not post_id.isdigit() or len(post_id) > 40:
        raise PublicationVerificationError("A valid numeric Mastodon post ID is required.", 422)
    server = _url(base_url)
    if server[3] != "/" or _url(url)[:3] != server[:3]:
        raise PublicationVerificationError("Publication URL must match the configured Mastodon server.")
    try:
        with httpx.Client(timeout=5, trust_env=False, follow_redirects=False, transport=transport) as client:
            owner = _get(client, f"{base_url}/api/v1/accounts/verify_credentials", token)
            status = _get(client, f"{base_url}/api/v1/statuses/{post_id}", token)
            source = _get(client, f"{base_url}/api/v1/statuses/{post_id}/source", token)
    except httpx.TimeoutException:
        raise PublicationVerificationError("Mastodon verification timed out. No reconciliation was recorded.", 504) from None
    except httpx.RequestError:
        raise PublicationVerificationError("Could not contact Mastodon for verification. No reconciliation was recorded.", 502) from None

    account = status.get("account")
    account_id = owner.get("id")
    if (
        not isinstance(account_id, str) or not account_id
        or not isinstance(account, dict) or account.get("id") != account_id
        or (expected_account_id is not None and account_id != expected_account_id)
    ):
        raise PublicationVerificationError("Publication does not belong to the job's configured account.")
    if (
        status.get("id") != post_id or source.get("id") != post_id
        or not isinstance(status.get("url"), str) or _url(status["url"]) != _url(url)
        or status.get("reblog") is not None or status.get("in_reply_to_id") is not None
        or status.get("visibility") != "private"
        or not isinstance(source.get("text"), str) or _text(source["text"]) != _text(expected_text)
        or source.get("spoiler_text", "") != ""
    ):
        raise PublicationVerificationError("Provider publication does not match the scheduled content and URL.")
    try:
        created_at = datetime.fromisoformat(status["created_at"])
        if created_at.tzinfo is None:
            raise ValueError
    except (ValueError, KeyError, TypeError):
        raise PublicationVerificationError("Mastodon returned an invalid publication timestamp.", 502) from None
    return MastodonPublication(post_id, url, account_id, created_at)
