from collections import deque
from pathlib import Path

from neptune.transport import Response

SERVICE = "example-holiday"
LABEL = "Holiday House"
FIXTURES = Path(__file__).parent / "fixtures"


def fixture(name: str) -> bytes:
    return (FIXTURES / f"{name}.data").read_bytes()


def portal(body: bytes, status: int = 200) -> Response:
    return Response(status, {"Content-Type": "text/x-script; charset=utf-8", "x-remix-response": "yes"}, body)


class MockTransport:
    supports_plan_changes = True

    def __init__(self, *responses):
        self.responses = deque(responses)
        self.requests = []

    async def request(self, method, url, *, headers, body=None):
        self.requests.append((method, url, headers, body))
        response = self.responses.popleft()
        if isinstance(response, Exception):
            raise response
        if callable(response):
            return await response()
        if isinstance(response, str):
            return portal(fixture(response))
        return response

    @property
    def methods(self):
        return [request[0] for request in self.requests]
