import httpx

from app.publishers.base import PublishResult
from app.publishers.errors import (
    AmbiguousPublishError, UnpublishedConfigurationError, PublishError, RetryablePublishError,
)
from app.publishers.retry import retry_delay
from app.publishers.mastodon_verification import MastodonPublication, verify_mastodon_publication

class MastodonPublisher:
    def __init__(
        self,
        base_url: str,
        access_token: str,
        *,
        transport: httpx.BaseTransport | None = None,
    ):
        self.base_url = base_url.rstrip("/")
        self._access_token = access_token
        self.transport = transport

    def verify_publication(
        self, post_id: str, url: str, expected_text: str,
        *, expected_account_id: str | None = None,
    ) -> MastodonPublication:
        return verify_mastodon_publication(
            self.base_url, self._access_token, post_id, url, expected_text,
            expected_account_id=expected_account_id, transport=self.transport,
        )

    def publish(self, text: str, idempotency_key: str) -> PublishResult:
        try:
            with httpx.Client(
                timeout=10,
                transport=self.transport,
                follow_redirects=False,
                trust_env=False,
            ) as client:
                response = client.post(
                    f"{self.base_url}/api/v1/statuses",
                    headers={
                        "Authorization": f"Bearer {self._access_token}",
                        "Idempotency-Key": idempotency_key,
                    },
                    data={
                        "status": text,
                        "visibility": "private",
                    },
                )
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
            raise RetryablePublishError(
                "Mastodon connection failed before dispatch.", failure_kind="infrastructure",
            ) from None
        except httpx.RequestError:
            raise AmbiguousPublishError("Connection lost during Mastodon dispatch.") from None

        if response.status_code == 429:
            raise RetryablePublishError(
                f"Mastodon returned HTTP {response.status_code}.",
                retry_after_seconds=retry_delay(response.headers),
                status_code=response.status_code,
            )

        if response.status_code in {401, 403}:
            raise UnpublishedConfigurationError(
                f"Mastodon returned HTTP {response.status_code}.",
                status_code=response.status_code,
            )

        if 500 <= response.status_code < 600:
            raise AmbiguousPublishError(
                "Mastodon returned a server error after dispatch.",
                status_code=response.status_code,
            )

        if response.status_code != 200:
            raise PublishError(
                f"Mastodon returned HTTP {response.status_code}.",
                status_code=response.status_code,
            )

        try:
            data = response.json()
        except ValueError:
            raise AmbiguousPublishError("Mastodon returned invalid JSON after dispatch.") from None

        if (
            not isinstance(data, dict)
            or not isinstance(data.get("id"), str)
            or not isinstance(data.get("url"), str)
        ):
            raise AmbiguousPublishError("Mastodon response is missing post details after dispatch.")

        return PublishResult(
            post_id=data["id"],
            url=data["url"],
        )
