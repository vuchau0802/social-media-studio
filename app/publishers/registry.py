from app.config import load_mastodon_settings, load_token_cipher
from app.publishers.base import SocialPublisher
from app.publishers.errors import ConfigurationError
from app.publishers.mastodon import MastodonPublisher
from app.publishers.mock import MockLinkedInPublisher, MockXPublisher
from app.repositories.accounts import find_account, load_account_token

PUBLISHERS: dict[str, SocialPublisher] = {
    "mock_x": MockXPublisher(),
    "mock_linkedin": MockLinkedInPublisher(),
}


def get_publisher(
    platform: str,
    *,
    account_id: int | None = None,
) -> SocialPublisher:
    if account_id is not None:
        if type(account_id) is not int or account_id <= 0:
            raise ConfigurationError("Invalid connected account ID.")

        if platform != "mastodon":
            raise ConfigurationError(
                "Connected accounts require the Mastodon adapter."
            )

        account = find_account(account_id)
        if account is None or account["platform"] != "mastodon":
            raise ConfigurationError("Connected Mastodon account not found.")

        try:
            token = load_account_token(
                account_id,
                cipher=load_token_cipher(),
            )
        except (ValueError, LookupError):
            raise ConfigurationError(
                "Connected account credentials are unavailable. "
                "Check encryption configuration or reconnect the account."
            ) from None

        return MastodonPublisher(
            base_url=account["server_url"],
            access_token=token,
        )

    if platform == "mastodon":
        settings = load_mastodon_settings()
        return MastodonPublisher(
            base_url=settings.base_url,
            access_token=settings.access_token,
        )

    if platform not in PUBLISHERS:
        raise ConfigurationError(f"No publisher configured for {platform}.")

    return PUBLISHERS[platform]