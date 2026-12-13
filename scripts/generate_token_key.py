import base64
import os
import secrets
from pathlib import Path

from dotenv import dotenv_values, set_key

ENV_PATH = Path(__file__).resolve().parents[1] / ".env"
KEY_NAME = "STUDIO_TOKEN_ENCRYPTION_KEY"


def generate_key(env_path: Path) -> bool:
    values = dotenv_values(env_path, interpolate=False)

    if os.environ.get(KEY_NAME) or values.get(KEY_NAME):
        return False

    encoded = base64.urlsafe_b64encode(
        secrets.token_bytes(32)
    ).decode("ascii")

    result = set_key(
        str(env_path),
        KEY_NAME,
        encoded,
        quote_mode="never",
        encoding="utf-8",
    )

    if result[0] is not True:
        raise RuntimeError("Could not save the encryption key.")

    return True


def main():
    try:
        created = generate_key(ENV_PATH)
    except (OSError, UnicodeError, RuntimeError):
        raise SystemExit("Could not update the local .env file.") from None

    if created:
        print("Encryption key generated and saved to the local .env file.")
    else:
        print("Encryption key already configured; existing value preserved.")


if __name__ == "__main__":
    main()