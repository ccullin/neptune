import json
import os
import stat
import tempfile
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from neptune import NeptuneClient
from neptune.config import plan_page_url
from neptune.exceptions import AuthenticationRequired, ConfigurationError, PortalLoaderError, SafetyError
from neptune.parser import PLAN_ROUTE, SERVICE_ROUTE
from neptune.playwright_auth import SIGN_IN_URL, PlaywrightSession, _at_portal, _playwright
from neptune.session_store import BrowserSessionStore
from tests.helpers import SERVICE, fixture

URL = plan_page_url(SERVICE) + ".data"
COOKIE = {"name": "fake-session", "value": "synthetic-private-value", "domain": "www.neptune.net.au",
          "path": "/", "expires": -1, "httpOnly": True, "secure": True, "sameSite": "Lax"}
IDENTITY_COOKIE = {**COOKIE, "domain": "identity.neptune.net.au", "value": "not-portal-state"}


def fake_response(status=200, *, headers=None, body=None):
    if headers is None:
        headers = {"Content-Type": "text/x-script; charset=utf-8"}
    return SimpleNamespace(status=status, headers=headers, body=AsyncMock(return_value=body or fixture("normal")),
                           dispose=AsyncMock())


class PlaywrightSessionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name) / "private"
        self.store = BrowserSessionStore(self.directory)
        self.session = PlaywrightSession(SERVICE, self.directory)
        self.client = NeptuneClient(self.session, auth=self.session)
        self.api = SimpleNamespace(get=AsyncMock(), post=AsyncMock(), dispose=AsyncMock(), storage_state=AsyncMock(
            return_value={"cookies": [COOKIE, IDENTITY_COOKIE], "origins": [{"origin": "https://example.invalid"}]}))
        self.page = SimpleNamespace(goto=AsyncMock(), wait_for_url=AsyncMock(),
                                    is_closed=Mock(return_value=False), wait_for_event=AsyncMock())
        self.browser_context = SimpleNamespace(new_page=AsyncMock(return_value=self.page),
                                               cookies=AsyncMock(return_value=[COOKIE]))
        self.browser = SimpleNamespace(new_context=AsyncMock(return_value=self.browser_context), close=AsyncMock())
        self.driver = SimpleNamespace(request=SimpleNamespace(new_context=AsyncMock(return_value=self.api)),
                                      chromium=SimpleNamespace(launch=AsyncMock(return_value=self.browser)))

        @asynccontextmanager
        async def engine():
            yield self.driver

        patcher = patch("neptune.playwright_auth._playwright", engine)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_login_checks_plan_from_portal_home_and_reuses_private_state(self):
        after_login = fake_response()
        status = fake_response(body=fixture("pending-away"))
        self.api.get.side_effect = [after_login, status]
        self.assertTrue((await self.client.login()).authenticated)
        self.driver.chromium.launch.assert_awaited_once_with(headless=False)
        self.browser.new_context.assert_awaited_once_with(ignore_https_errors=False)
        self.page.goto.assert_awaited_once_with(SIGN_IN_URL, wait_until="domcontentloaded", timeout=30_000)
        self.page.wait_for_url.assert_awaited_once_with(_at_portal, wait_until="domcontentloaded", timeout=600_000)
        self.browser_context.cookies.assert_awaited_once_with(URL)
        self.assertEqual(stat.S_IMODE(self.directory.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(self.store.path.stat().st_mode), 0o600)
        self.assertEqual(json.loads(self.store.path.read_text()), {"service_id": SERVICE, "cookies": [COOKIE]})

        client = NeptuneClient(PlaywrightSession(SERVICE, self.directory))
        result = await client.get_subscription(SERVICE)
        self.assertEqual(result.current_plan.neptune_id, "NBN-500-50")
        self.assertEqual(result.pending_change.plan.neptune_id, "SLC-NBN-10-10")
        self.driver.chromium.launch.assert_awaited_once()
        self.assertEqual(self.api.get.await_count, 2)
        for request in self.api.get.await_args_list:
            self.assertEqual(request.args, (URL,))
            self.assertEqual(request.kwargs["max_redirects"], 0)
            self.assertEqual(request.kwargs["max_retries"], 0)
        self.api.dispose.assert_awaited()
        self.assertEqual(self.driver.request.new_context.await_args.kwargs["storage_state"],
                         {"cookies": [COOKIE], "origins": []})
        self.assertFalse(self.driver.request.new_context.await_args.kwargs["ignore_https_errors"])
        after_login.dispose.assert_awaited_once()
        status.dispose.assert_awaited_once()

    async def test_expired_state_does_not_open_browser_or_leak_headers(self):
        self.store.save(SERVICE, [COOKIE])
        raw = fake_response(302, headers={"Location": "https://example.invalid/?secret=synthetic-private-value",
                                          "Set-Cookie": "private=synthetic-private-value"})
        self.api.get.return_value = raw
        with self.assertRaisesRegex(AuthenticationRequired, "Run login again") as caught:
            await self.client.get_subscription(SERVICE)
        self.assertNotIn("synthetic-private-value", str(caught.exception))
        self.driver.chromium.launch.assert_not_awaited()
        raw.body.assert_not_awaited()
        self.api.get.assert_awaited_once()

    async def test_unsuccessful_login_does_not_persist_state(self):
        for raw, error in ((fake_response(403, headers={"CF-Mitigated": "challenge"}), AuthenticationRequired),
                           (fake_response(body=fixture("normal").replace(b'SUBSCRIPTION#example-holiday',
                                                                         b'SUBSCRIPTION#other')), SafetyError)):
            with self.subTest(status=raw.status), self.assertRaises(error):
                self.api.get.return_value = raw
                await self.client.login()
        self.assertFalse(self.store.path.exists())
        self.assertEqual(self.browser.close.await_count, 2)

    async def test_mismatched_plan_loader_id_does_not_save_session(self):
        wire = json.loads(fixture("normal"))
        plan = wire[wire[0][f"_{wire.index(PLAN_ROUTE)}"]]
        data = wire[plan[f'_{wire.index("data")}']]
        sub = wire[data[f'_{wire.index("sub")}']]
        sub[f'_{wire.index("id")}'] = len(wire)
        wire.append("SUBSCRIPTION#different-service")
        self.api.get.return_value = fake_response(body=json.dumps(wire).encode())
        with self.assertRaisesRegex(SafetyError, "does not match the request"):
            await self.client.login()
        self.assertEqual(self.api.get.await_args.args, (URL,))
        self.assertFalse(self.store.path.exists())

    async def test_loader_error_identifies_route_and_keeps_browser_available(self):
        hint = Mock()
        session = PlaywrightSession(SERVICE, self.directory, on_loader_error=hint)
        for route, name in ((SERVICE_ROUTE, "service"), (PLAN_ROUTE, "plan")):
            wire = json.loads(fixture("normal"))
            envelope = wire[wire[0][f"_{wire.index(route)}"]]
            payload = wire[envelope[f'_{wire.index("data")}']]
            payload[f"_{len(wire)}"] = len(wire) + 1
            wire.extend(["error", "synthetic private error detail"])
            self.api.get.return_value = fake_response(body=json.dumps(wire).encode())
            with self.subTest(route=route), self.assertRaisesRegex(PortalLoaderError, f"{name} loader") as caught:
                await session.login()
            self.assertNotIn("private error detail", str(caught.exception))
            self.assertNotIn("private error detail", hint.call_args.args[0])
            self.assertIn("Chromium is open for inspection", hint.call_args.args[0])
        self.page.wait_for_event.assert_awaited_with("close", timeout=0)
        self.assertEqual(self.page.wait_for_event.await_count, 2)
        self.assertFalse(self.store.path.exists())

    async def test_read_requires_saved_state_and_rejects_other_requests(self):
        with self.assertRaisesRegex(AuthenticationRequired, "No browser session"):
            await self.client.get_subscription(SERVICE)
        for method, url, body in (("POST", URL, b"write"), ("GET", URL, b"write"),
                                  ("GET", plan_page_url("primary") + ".data", None),
                                  ("GET", URL + "?extra=1", None), ("GET", "https://example.invalid/", None)):
            with self.subTest(url=url), self.assertRaises(SafetyError):
                await self.session.request(method, url, headers={}, body=body)
        self.driver.request.new_context.assert_not_awaited()

    async def test_opt_in_transport_posts_only_once_to_the_configured_endpoint(self):
        self.store.save(SERVICE, [COOKIE])
        raw = fake_response(302, headers={"Location": "https://example.invalid"})
        self.api.post.return_value = raw
        writable = PlaywrightSession(SERVICE, self.directory, allow_plan_changes=True)
        form = b"subId=SUBSCRIPTION%23example-holiday&planID=SLC-NBN-10-10&action=update"
        with self.assertRaises(SafetyError):
            await writable.request("POST", plan_page_url("primary") + ".data", headers={}, body=form)
        result = await writable.request("POST", URL, headers={"Cookie": "ignored"}, body=form)
        self.assertEqual(result.status, 302)
        self.api.post.assert_awaited_once_with(URL, data=form, headers={
            "Accept": "text/x-script", "Origin": "https://www.neptune.net.au", "Referer": plan_page_url(SERVICE),
            "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
        }, max_redirects=0, max_retries=0, fail_on_status_code=False)
        self.driver.chromium.launch.assert_not_awaited()
        self.api.get.assert_not_awaited()
        raw.body.assert_not_awaited()
        raw.dispose.assert_awaited_once()

    async def test_does_not_forward_caller_auth_headers_and_local_logout(self):
        self.store.save(SERVICE, [COOKIE])
        self.api.get.return_value = fake_response()
        await self.session.request("GET", URL, headers={"Authorization": "private", "Cookie": "private"})
        self.assertEqual(self.api.get.await_args.kwargs["headers"],
                         {"Accept": "text/x-script", "Cache-Control": "no-cache"})
        logout_client = NeptuneClient(self.session, auth=PlaywrightSession(None, self.directory))
        self.assertFalse((await logout_client.logout()).authenticated)
        self.assertFalse(self.store.path.exists())
        self.api.get.assert_awaited_once()

    async def test_insecure_session_file_and_cross_service_binding_fail_closed(self):
        self.store.save("other", [COOKIE])
        with self.assertRaises(SafetyError):
            await self.client.get_subscription(SERVICE)
        self.store.save(SERVICE, [COOKIE])
        self.store.path.chmod(0o644)
        with self.assertRaises(SafetyError):
            await self.client.get_subscription(SERVICE)
        self.store.path.unlink()
        target = self.directory / "unrelated"
        target.write_text("{}")
        self.store.path.symlink_to(target)
        with self.assertRaises(SafetyError):
            await self.client.get_subscription(SERVICE)
        with self.assertRaises(SafetyError):
            self.store.save(SERVICE, [COOKIE])
        self.assertEqual(target.read_text(), "{}")
        self.driver.request.new_context.assert_not_awaited()


class BrowserUtilityTests(unittest.IsolatedAsyncioTestCase):
    async def test_debug_modes_are_not_allowed(self):
        for variable in ("DEBUG", "PWDEBUG", "NODE_DEBUG", "NODE_DEBUG_NATIVE"):
            with patch.dict(os.environ, {variable: "1"}, clear=True), self.assertRaises(ConfigurationError):
                async with _playwright():
                    self.fail("Should stop before initializing Playwright")

    def test_accepts_portal_home_on_neptune_origin(self):
        self.assertTrue(_at_portal("https://www.neptune.net.au/portal"))
        self.assertTrue(_at_portal("https://www.neptune.net.au/portal/internet/example/plan"))
        for url in ("https://www.neptune.net.au/portals", "https://identity.neptune.net.au/portal",
                    "https://www.neptune.net.au.example.invalid/portal", "http://www.neptune.net.au/portal"):
            with self.subTest(url=url):
                self.assertFalse(_at_portal(url))
