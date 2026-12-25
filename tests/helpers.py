import json
from collections import deque
from pathlib import Path

from neptune.decoder import Special
from neptune.parser import PLAN_ROUTE, SERVICE_ROUTE
from neptune.transport import Response

SERVICE = "example-holiday"
LABEL = "Holiday House"
FIXTURES = Path(__file__).parent / "fixtures"


def fixture(name: str) -> bytes:
    return (FIXTURES / f"{name}.data").read_bytes()


def with_provider_hold(body: bytes, *, service, plan) -> bytes:
    """Alter hold fields in a synthetic fixture while preserving indexed references."""
    slots = json.loads(body)
    key = "plan_change_held_reason"
    if key not in slots:
        slots.append(key)
    hold = f"_{slots.index(key)}"
    for route, value in ((SERVICE_ROUTE, service), (PLAN_ROUTE, plan)):
        envelope = slots[slots[0][f"_{slots.index(route)}"]]
        data = slots[envelope[f'_{slots.index("data")}']]
        sub = slots[data[f'_{slots.index("sub")}']]
        if value is ...:
            sub.pop(hold, None)
        elif value is None or value is Special.UNDEFINED:
            sub[hold] = -5 if value is None else -7
        else:
            sub[hold] = len(slots)
            slots.append(value)
    return (json.dumps(slots, separators=(",", ":")) + "\n").encode()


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
