import httpx

from app.config import load_operator_settings


def main():
    settings = load_operator_settings()
    with httpx.Client(base_url="http://127.0.0.1:8000", trust_env=False, timeout=5) as client:
        if client.get("/dashboard").status_code != 401:
            raise SystemExit("Dashboard did not reject anonymous access.")
        response = client.get("/dashboard", auth=(settings.username, settings.password))
        if response.status_code != 200:
            raise SystemExit("Authenticated dashboard request failed.")
    print("Dashboard authentication verified: anonymous 401, operator 200.")


if __name__ == "__main__":
    main()
