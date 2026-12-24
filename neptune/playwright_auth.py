"""Interactive login and an allowlisted Playwright HTTP transport (read-only by default)."""

import os
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import TYPE_CHECKING, Literal
from urllib.parse import urlsplit

from .config import ORIGIN, plan_page_url, valid_id
from .decoder import MAX_BYTES
from .exceptions import (
    AuthenticationRequired, ConfigurationError, PortalLoaderError, SafetyError, TransportError, UnexpectedResponse,
)
from .models import AuthenticationState
from .parser import verify_subscription_session
from .session_store import DEFAULT_SESSION_DIR, BrowserSessionStore
from .transport import Response

if TYPE_CHECKING:
    from playwright.async_api import APIRequestContext, Playwright

# The public Neptune homepage links here. Let the normal browser flow handle redirects.
SIGN_IN_URL = ORIGIN + "/auth/ory/login"
_READ_HEADERS = {"Accept": "text/x-script", "Cache-Control": "no-cache"}
_RESPONSE_HEADERS = {"content-type", "x-remix-response", "cf-mitigated"}


@asynccontextmanager
async def _playwright() -> AsyncIterator["Playwright"]:
    debug_vars = ("DEBUG", "NODE_DEBUG", "NODE_DEBUG_NATIVE")
    if any(os.environ.get(name) for name in debug_vars) or os.environ.get("PWDEBUG") not in (None, "", "0"):
        raise ConfigurationError("Unset Playwright and Node debug variables before using the portal; logs may expose session data.")
    try:
        from playwright.async_api import Error, TimeoutError as PlaywrightTimeout, async_playwright
    except ImportError:
        raise ConfigurationError("Install the optional provider with `python3 -m pip install '.[playwright]'`.") from None
    try:
        async with async_playwright() as driver:
            yield driver
    except PlaywrightTimeout:
        raise TransportError("The browser login or portal request timed out. No automatic retry was made.") from None
    except (Error, OSError):
        raise TransportError("Playwright could not complete the operation. For login, install Chromium with "
                             "`python3 -m playwright install chromium` and complete the browser flow.") from None


def _at_portal(url: str) -> bool:
    parsed = urlsplit(url)
    return (parsed.scheme == "https" and parsed.netloc == "www.neptune.net.au"
            and (parsed.path == "/portal" or parsed.path.startswith("/portal/")))


async def _read(api: "APIRequestContext", url: str) -> Response:
    raw = await api.get(url, headers=_READ_HEADERS, max_redirects=0, max_retries=0, fail_on_status_code=False)
    try:
        headers = {key.lower(): value for key, value in raw.headers.items() if key.lower() in _RESPONSE_HEADERS}
        body = b""
        if (raw.status in (200, 202) and headers.get("cf-mitigated", "").lower() != "challenge"
                and headers.get("content-type", "").split(";", 1)[0].strip().lower() == "text/x-script"):
            body = await raw.body()
            if len(body) > MAX_BYTES:
                raise UnexpectedResponse("Portal response exceeds the size limit.")
        return Response(raw.status, headers, body)
    finally:
        await raw.dispose()


class PlaywrightSession:
    def __init__(self, holiday_service_id: str | None, session_dir: Path = DEFAULT_SESSION_DIR, *,
                 on_loader_error: Callable[[str], None] | None = None, allow_plan_changes: bool = False) -> None:
        if holiday_service_id is not None and not valid_id(holiday_service_id):
            raise ConfigurationError("Invalid configured holiday service ID.")
        self._service_id = holiday_service_id
        self._store = BrowserSessionStore(session_dir)
        self._on_loader_error = on_loader_error
        self._allow_plan_changes = allow_plan_changes

    @property
    def supports_plan_changes(self) -> bool:
        return self._allow_plan_changes

    def _holiday(self) -> str:
        if self._service_id is None:
            raise ConfigurationError("Set NEPTUNE_HOLIDAY_SERVICE_ID to the holiday subscription ID before live access.")
        return self._service_id

    async def login(self) -> AuthenticationState:
        service_id = self._holiday()
        url = plan_page_url(service_id) + ".data"
        async with _playwright() as driver:
            browser = await driver.chromium.launch(headless=False)
            try:
                context = await browser.new_context(ignore_https_errors=False)
                page = await context.new_page()
                await page.goto(SIGN_IN_URL, wait_until="domcontentloaded", timeout=30_000)
                await page.wait_for_url(_at_portal, wait_until="domcontentloaded", timeout=600_000)
                cookies = await context.cookies(url)
                if not cookies:
                    raise AuthenticationRequired("No portal cookies are available. Complete the normal browser login.")
                # Probe with the same API transport used by subsequent status calls.
                api = await driver.request.new_context(storage_state={"cookies": cookies, "origins": []},
                                                       ignore_https_errors=False, timeout=25_000)
                try:
                    verify_subscription_session(await _read(api, url), service_id)
                    state = await api.storage_state()
                finally:
                    await api.dispose()
            except PortalLoaderError as exc:
                if self._on_loader_error is not None and not page.is_closed():
                    self._on_loader_error(f"{exc}\nCheck that NEPTUNE_HOLIDAY_SERVICE_ID is the ID in the "
                                          "holiday service URL, not the AVC number. No new session was saved. "
                                          "Chromium is open for inspection. Close the tab when finished.")
                    # Closing the tab or browser may interrupt the event listener.
                    with suppress(Exception):
                        await page.wait_for_event("close", timeout=0)
                raise
            finally:
                await browser.close()
        self._store.save(service_id, state["cookies"])
        return AuthenticationState(True)

    async def logout(self) -> AuthenticationState:
        # Server-side invalidation is not part of this provider. Do not guess a logout endpoint.
        self._store.clear()
        return AuthenticationState(False, interactive_required=True)

    async def request(self, method: Literal["GET", "POST"], url: str, *,
                      headers: Mapping[str, str], body: bytes | None = None) -> Response:
        reading = method == "GET" and body is None
        if not reading and (method != "POST" or body is None or not self.supports_plan_changes):
            raise SafetyError("The configured transport is read-only or the request is not permitted.")
        service_id = self._holiday()
        page = plan_page_url(service_id)
        if url != page + ".data":
            raise SafetyError("Live requests are restricted to the configured holiday plan endpoint.")
        storage_state = self._store.load(service_id)
        # Do not forward caller-supplied cookies, auth headers or URLs to another origin.
        async with _playwright() as driver:
            api = await driver.request.new_context(storage_state=storage_state,
                                                   ignore_https_errors=False, timeout=25_000)
            try:
                if reading:
                    return await _read(api, url)
                # One submission, with only the known same-origin form headers.
                # Neither an HTTP redirect nor a socket failure is replayed.
                raw = await api.post(url, data=body, headers={
                    "Accept": _READ_HEADERS["Accept"], "Origin": ORIGIN, "Referer": page,
                    "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
                }, max_redirects=0, max_retries=0, fail_on_status_code=False)
                try:
                    return Response(raw.status)
                finally:
                    await raw.dispose()
            finally:
                await api.dispose()