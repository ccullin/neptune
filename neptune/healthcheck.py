"""Container liveness probe; never contacts Neptune or prints the bridge token."""

import os
from http.client import HTTPConnection

from .api import read_token


def main() -> int:
    connection = HTTPConnection("127.0.0.1", 8080, timeout=3)
    try:
        connection.request("GET", "/health", headers={"Authorization": f"Bearer {read_token(os.environ)}"})
        return 0 if connection.getresponse().status == 200 else 1
    except Exception:
        return 1
    finally:
        connection.close()


if __name__ == "__main__":
    raise SystemExit(main())
