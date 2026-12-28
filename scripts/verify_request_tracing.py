import argparse
import json
import subprocess
import time
from urllib.request import Request, urlopen
from uuid import UUID, uuid4


def verify(base_url: str) -> str:
    probe = f"tracing-probe-{uuid4()}"
    request = Request(
        f"{base_url.rstrip('/')}/health?access_token={probe}",
        headers={"Authorization": f"Bearer {probe}"},
    )

    with urlopen(request, timeout=5) as response:
        request_id = response.headers.get("X-Request-ID")
        if response.status != 200 or json.load(response) != {"status": "ok"}:
            raise RuntimeError("Health request did not return the expected response.")

    try:
        valid_id = bool(request_id) and UUID(request_id).version == 4
    except ValueError:
        valid_id = False
    if not valid_id:
        raise RuntimeError("Response did not include a valid UUID4 request ID.")

    for _ in range(10):
        result = subprocess.run(
            [
                "docker", "compose", "logs", "--no-log-prefix", "--no-color",
                "--tail", "200", "api",
            ],
            capture_output=True, text=True, check=True, timeout=10,
        )
        output = result.stdout + result.stderr
        if probe in output:
            raise RuntimeError("The dummy credential probe appeared in API logs.")

        for line in output.splitlines():
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if not isinstance(record, dict) or record.get("request_id") != request_id:
                continue
            if (
                record.get("event") != "http_request"
                or record.get("method") != "GET"
                or record.get("route") != "/health"
                or record.get("status") != 200
            ):
                raise RuntimeError("The matching request log has unexpected fields.")
            return request_id

        time.sleep(0.2)

    raise RuntimeError("No structured API log matched the response request ID.")


def main():
    parser = argparse.ArgumentParser(description="Verify Docker API request tracing.")
    parser.add_argument("--base-url", default="http://127.0.0.1:8002")
    args = parser.parse_args()
    request_id = verify(args.base_url)
    print(f"Request tracing and access-log privacy verified: {request_id}")


if __name__ == "__main__":
    main()
