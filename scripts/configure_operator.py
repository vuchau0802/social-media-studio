from getpass import getpass
from pathlib import Path

from dotenv import set_key

from app.config import OperatorSettings
from app.publishers.errors import ConfigurationError

ENV_PATH = Path(__file__).resolve().parents[1] / ".env"


def main():
    try:
        username = input("Operator username [admin]: ").strip() or "admin"
        password = getpass("Operator password (12–256 characters): ")
        if password != getpass("Confirm password: "):
            raise SystemExit("Passwords did not match; no settings changed.")
        settings = OperatorSettings(username, password)
        for name, value in (
            ("STUDIO_OPERATOR_USERNAME", settings.username),
            ("STUDIO_OPERATOR_PASSWORD", settings.password),
        ):
            if set_key(str(ENV_PATH), name, value, quote_mode="always")[0] is not True:
                raise OSError
    except ConfigurationError:
        raise SystemExit("Use a valid username and a password of 12–256 characters.") from None
    except (OSError, UnicodeError):
        raise SystemExit("Could not save operator settings to the local .env file.") from None
    print("Operator credentials saved to the local .env file. Password was not printed.")


if __name__ == "__main__":
    main()
