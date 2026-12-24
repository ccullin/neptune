from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import ClassVar, Literal, Protocol

from .exceptions import SafetyError


@dataclass(frozen=True)
class Response:
    status: int
    headers: Mapping[str, str] = field(default_factory=dict, repr=False)
    body: bytes = field(default=b"", repr=False)

    def header(self, name: str) -> str:
        return next((value for key, value in self.headers.items() if key.lower() == name.lower()), "")


class Transport(Protocol):
    """A session-bound async transport. No redirects, POST retries or raw request logging.

    Adapters must enforce TLS verification and normalize connection failures to
    TransportError (or TimeoutError). Only GET and POST to the portal are used.
    """

    @property
    def supports_plan_changes(self) -> bool: ...

    async def request(self, method: Literal["GET", "POST"], url: str, *,
                      headers: Mapping[str, str], body: bytes | None = None) -> Response: ...


@dataclass(frozen=True)
class FixtureTransport:
    supports_plan_changes: ClassVar[bool] = False
    body: bytes = field(repr=False)

    async def request(self, method: Literal["GET", "POST"], url: str, *,
                      headers: Mapping[str, str], body: bytes | None = None) -> Response:
        if method != "GET":
            raise SafetyError("Offline fixtures cannot submit requests.")
        return Response(200, {"Content-Type": "text/x-script; charset=utf-8", "X-Remix-Response": "yes"},
                        self.body)
