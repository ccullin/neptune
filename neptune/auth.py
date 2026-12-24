"""Session lifecycle boundary for the interactive provider or a future official API."""

from typing import Protocol

from .models import AuthenticationState


class AuthProvider(Protocol):
    """Own the same session as the client's transport; never auto-login or replay writes."""

    async def login(self) -> AuthenticationState: ...

    async def logout(self) -> AuthenticationState: ...
